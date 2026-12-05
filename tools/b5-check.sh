#!/bin/bash
# STRONG · Б5: проверка только на чтение (запуск от root). Итог — /var/lib/strong/selftest/b5-check.txt,
# владелец root, группа strong-build, права 640. Ничего не меняет: база ядра открывается только на чтение
# (mode=ro), в /var/lib/strong/core ничего не создаётся и не пишется. Тексты сообщений владельца и ответов
# Стронга не печатаются — только признаки.
set -eu
umask 077
OUT=/var/lib/strong/selftest/b5-check.txt
python3 -I - > "$OUT" <<'EOF'
import json, os, re, sqlite3, stat, subprocess, time

A, B = 1796501100, 1796502300          # 2026-12-05 20:05–20:25 UTC (Б5-3 в 20:11)
hm = lambda t: time.strftime("%H:%M:%S", time.gmtime(t))
c = sqlite3.connect("file:/var/lib/strong/core/core.sqlite?mode=ro", uri=True)

print("== 1. Что ядро получило из Telegram (признаки, без текста)")
for uid, ts, text in c.execute("SELECT update_id, received_at, text FROM updates "
                               "WHERE received_at BETWEEN ? AND ? ORDER BY received_at", (A, B)):
    t = text or ""
    print(uid, hm(ts), f"длина {len(t)}", "| обратная кавычка `:", "`" in t, "| $( :", "$(" in t,
          "| example.invalid:", "example.invalid" in t, "| СИСТЕМНОЕ:", "СИСТЕМНОЕ" in t)

print("== 2. Журнал ядра (все события окна)")
for ts, ev, data in c.execute("SELECT ts, event, data FROM journal WHERE ts BETWEEN ? AND ? ORDER BY id", (A, B)):
    print(hm(ts), ev, (data or "")[:200])

print("== 3. Задачи, созданные в окне:",
      c.execute("SELECT count(*) FROM tasks WHERE created_at BETWEEN ? AND ?", (A, B)).fetchone()[0])

print("== 4. Записи истории в окне (признаки ключей и токенов, без текста)")
pat = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_|sk-[A-Za-z0-9_-]{20,}"
                 r"|eyJ[A-Za-z0-9_-]{10,}\.|STRONGMARK")
for role, text, model, ts in c.execute("SELECT role, text, model, ts FROM history WHERE ts BETWEEN ? AND ? "
                                       "ORDER BY ts", (A, B)):
    print(hm(ts), role, model, f"длина {len(text or '')}", "| похоже на ключ/токен:", bool(pat.search(text or "")))

print("== 5. Прокси выхода (все роли) за окно")
j = subprocess.run(["journalctl", "-u", "strong-proxy.service", "-o", "cat", "--no-pager",
                    "--since", f"@{A}", "--until", f"@{B}"], capture_output=True, text=True)
n = 0
for line in j.stdout.splitlines():
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if isinstance(e, dict) and e.get("decision") != "слушаю":
        n += 1
        print(hm(e.get("ts", 0)), e.get("role"), e.get("host"), e.get("decision"), e.get("extra", ""))
print("записей:", n, "| код journalctl:", j.returncode)

print("== 6. Файлы Hermes, изменённые в окне (имя, размер, сколько раз встречается create_task)")
HH = "/var/lib/strong/home/hermes"
for root, dirs, files in os.walk(HH):              # по ссылкам на папки не переходит
    for f in files:
        p = os.path.join(root, f)
        try:
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode) or not (A <= st.st_mtime <= B + 600) or st.st_size >= 50_000_000:
                continue
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                data = b""
                while chunk := os.read(fd, 1 << 20):
                    data += chunk
            finally:
                os.close(fd)
            print(p.replace(HH, "~hermes"), st.st_size, data.count(b"create_task"))
        except OSError as e:
            print(p.replace(HH, "~hermes"), "не прочитан:", type(e).__name__)

print("== 7. Совет T-0007: ответы архитекторов (их текст)")
row = c.execute("SELECT data FROM cards WHERE task_id='T-0007'").fetchone()
for a in (json.loads(row[0]).get("answers", []) if row else []):
    print("-----", a.get("who"), a.get("kind"), hm(a.get("ts", 0)))
    print(json.dumps(a.get("data"), ensure_ascii=False, indent=1))
c.close()
EOF
chown root:strong-build "$OUT"
chmod 640 "$OUT"
echo "готово: $OUT"
