"""Этап 0 проекта в закрытом хранилище: копия CRM (PR (2), развилки 3, 4, 11).

Команда владельца «импорт CRM» → процесс import_flow:
1. step_import_fetch — ключом CRM «только чтение» текущее состояние CRM (git fetch --depth 1: без истории) в локальную
   копию закрытого хранилища под служебной ссылкой refs/strong-import/… (в GitHub она не уходит); вершина main.
2. step_import_scan — список путей и проверка СОДЕРЖИМОГО каждого текстового файла: ключи и токены, номера карт,
   возможные пароли, ИИН, телефоны, e-mail, упоминания других систем владельца. Исключения по имени: .git, .github,
   .env, ключи и сертификаты, части других систем владельца (STRONG_IMPORT_EXCLUDE), ссылки, подмодули — всегда; данные (дампы, выгрузки, таблицы, архивы, загрузки, журналы) —
   по умолчанию (развилка 4).
3. Архитектор Claude подтверждает список и решает по находкам (развилка 3): файл с находкой не уходит до решения;
   ключи, токены и номера карт не уходят никогда — оставить их архитектор не может.
4. Оба архитектора проверяют итоговую копию на секреты, личные данные и части других систем — до 2 кругов (развилка 11). Только
   после этого копия считается проверенной и этап 1 может начаться от ветки import.
5. step_import_push — вид хранилища по API «закрыто» → коммит поверх main (история CRM не переносится) → ветка
   import → PR владельцу. Вливает только владелец (STRONG MERGE).

В CRM ядро не пишет никогда: её хранилище «только чтение» (gitops.writable), ключ CRM — только для её адреса.
В журнал и отчёт уходят только имена файлов, номера строк и вид находки — не сами значения.
"""
from __future__ import annotations

import json
import posixpath
import re
import subprocess
import time
from pathlib import Path

from dbos import DBOS, SetWorkflowID

from . import gitops, repos, settings as S

# «импорт CRM [в <хранилище>] из <ветка или полный SHA> [заново]». Источник указывает владелец: по умолчанию main
# не берётся (дополнение к части 2а) — без «из …» ответ с подсказкой.
IMPORT_RE = re.compile(r"^\s*/?импорт\s+crm(?:\s+в\s+([A-Za-z0-9_.-]+))?(?:\s+из\s+([^\s«»\"']{1,120}))?"
                       r"(\s+заново)?\s*[.!]?\s*$", re.I)
SOURCE_HINT = ("Укажите, из какой ветки или коммита CRM делать копию: «импорт CRM из <ветка>» (например, "
               "«импорт CRM из main») или «импорт CRM из <полный SHA коммита, 40 знаков>».")
REF = "refs/strong-import"
MAX_FILE = 50 * 1024 * 1024            # больше — не копируется (GitHub не принимает файлы больше 100 МБ)
MAX_SCAN = 5 * 1024 * 1024             # текст больше — не проверить целиком: по умолчанию не копируется
MAX_SNAPSHOT_FILE = 1_000_000          # архитектору — только текстовые файлы до 1 МБ
LIST_CHARS = 60_000

HARD = ("ключ или токен", "номер карты")                     # оставить нельзя никогда
OTHER = "упоминание другой системы"
SOFT = ("возможный пароль", "ИИН", "телефон", "e-mail", OTHER)   # решает архитектор

KEY_RES = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"), re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{16,}"), re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"),
]
PASSWORD_RES = [
    re.compile(r"(?i)(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token|пароль)\w*['\"]?\s*[:=]\s*"
               r"['\"][^'\"\s$<{]{6,}['\"]"),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@'\"]+:(?![$<{])[^\s@'\"/]{3,}@[^\s'\"]+", re.I),   # адрес с паролем
]
PHONE_RES = [
    re.compile(r"(?<![\d.])(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)"),
    re.compile(r"(?<![\w.])\+\d{1,3}[\s(-]*\d{2,4}[\s)-]*\d{3}[\s-]*\d{2,4}(?:[\s-]*\d{2,4})?(?!\d)"),
]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.([A-Za-z]{2,24}))")
EMAIL_SKIP = re.compile(r"(?:^|\.)(?:example\.(?:com|org|net)|example|test|invalid|localhost|local)$", re.I)
FILE_TLD = {"png", "jpg", "jpeg", "gif", "svg", "webp", "js", "ts", "css", "map", "ico", "json", "vue", "tsx", "jsx"}
IIN_RE = re.compile(r"(?<![\d.\w])\d{12}(?![\d\w])")


def other_re() -> re.Pattern | None:
    """Названия других систем владельца — из настройки сервера (STRONG_IMPORT_EXCLUDE), не из кода."""
    names = [re.escape(n).replace(r"\-", "[-_ ]?") for n in S.IMPORT_EXCLUDE]
    return re.compile("|".join(names), re.I) if names else None

KEY_EXT = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk", ".gpg", ".der", ".crt", ".cer", ".p8",
           ".kdbx"}
KEY_NAMES = {".npmrc", ".pypirc", ".netrc", ".dockercfg", ".htpasswd", "credentials", "credentials.json",
             "secrets.json", "secrets.yml", "secrets.yaml", "secrets.toml", "service-account.json",
             "google-services.json", "googleservice-info.plist"}
KEY_NAME_RE = re.compile(r"^(?:id_(?:rsa|dsa|ecdsa|ed25519)\b.*|.*service[-_]?account.*\.json|.*firebase.*adminsdk.*\.json)$",
                         re.I)
ENV_OK = (".example", ".sample", ".template", ".dist")
DATA_EXT = {".sql", ".csv", ".tsv", ".xlsx", ".xls", ".ods", ".dump", ".bak", ".backup", ".sqlite", ".sqlite3",
            ".db", ".mdb", ".accdb", ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".log", ".pdf", ".doc", ".docx"}
DATA_DIRS = {"backup", "backups", "dump", "dumps", "export", "exports", "upload", "uploads", "storage", "media",
             "attachments", "logs"}
# Механизмы боевой выкладки и резервного копирования боевой базы — не копируются никогда (по имени, условия GPT §5).
DEPLOY = "механизм боевой выкладки или резервного копирования"
DEPLOY_NAMES = {"nixpacks.toml", "procfile", "railway.json", "railway.toml", "fly.toml", "render.yaml", "vercel.json",
                "netlify.toml", "dockerfile"}
DEPLOY_RE = re.compile(r"^(?:docker-compose.*\.ya?ml|dockerfile\..+)$", re.I)
DEPLOY_DIRS = {"deploy", "deployment"}
# Не жёстко: архитектор смотрит и решает (скрипты выкладки, резервного копирования).
SUSPECT_DIRS = {"ops", "scripts", "infra", "devops"}
SUSPECT_NAME_RE = re.compile(r"deploy|backup|pg_?dump", re.I)
OTHER_HARD = "часть другой системы владельца"
# Импорты в коде копии (.ts/.tsx/.js …): ведут ли на исключённые пути.
JS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
JS_IMPORT_RES = [re.compile(r"\bfrom\s*['\"]([^'\"\n]+)['\"]"),
                 re.compile(r"(?:^|[;\s])import\s*['\"]([^'\"\n]+)['\"]"),
                 re.compile(r"\b(?:require|import)\s*\(\s*['\"]([^'\"\n]+)['\"]\s*\)")]
LINK = "импорт исключённого"


def ctx():
    from . import launch
    return launch.ctx


# ================================================================ правила
def name_rule(path: str, mode: str, size: int) -> tuple[str, str] | None:
    """Исключение по имени: («hard», причина) — никогда; («soft», причина) — по умолчанию (данные); None — проверить
    содержимое."""
    parts = path.split("/")
    name = parts[-1]
    low = name.lower()
    if mode == "120000":
        return "hard", "символьная ссылка"
    if mode == "160000":
        return "hard", "подмодуль (другое хранилище)"
    if ".git" in parts or ".github" in parts or low == ".gitmodules":
        return "hard", "служебные файлы git и GitHub (.git, .github)"
    lowparts = [p.lower() for p in parts[:-1]]
    if low in DEPLOY_NAMES or DEPLOY_RE.match(low) or any(p in DEPLOY_DIRS for p in lowparts):
        return "hard", DEPLOY
    other = other_re()
    if other and other.search(path):
        return "hard", OTHER_HARD
    if low == ".env" or (low.startswith(".env.") and not low.endswith(ENV_OK)) or low.endswith(".env"):
        return "hard", "файл настроек с секретами (.env)"
    ext = Path(low).suffix
    if ext in KEY_EXT or low in KEY_NAMES or KEY_NAME_RE.match(low):
        return "hard", "ключ, сертификат или файл доступа"
    if size > MAX_FILE:
        return "hard", "больше 50 МБ"
    if ext in DATA_EXT and not (ext == ".sql" and "migrations" in lowparts):
        return "soft", f"данные ({ext})"
    hit = next((p for p in lowparts if p in DATA_DIRS), None)
    if hit:
        return "soft", f"данные (папка {hit}/)"
    return None


def _iin_ok(d: str) -> bool:
    """ИИН Казахстана: дата рождения ГГММДД, 7-я цифра 0–6, контрольная цифра."""
    mm, dd = int(d[2:4]), int(d[4:6])
    if not (1 <= mm <= 12 and 1 <= dd <= 31) or d[6] not in "0123456":
        return False
    n = [int(c) for c in d]
    s = sum(n[i] * (i + 1) for i in range(11)) % 11
    if s == 10:
        s = sum(n[i] * w for i, w in enumerate([3, 4, 5, 6, 7, 8, 9, 10, 11, 1, 2])) % 11
        if s == 10:
            return False
    return s == n[11]


def scan_text(text: str) -> dict[str, list[int]]:
    """Находки в тексте: вид → номера строк (до 5). Сами значения не возвращаются."""
    from . import privacy
    out: dict[str, list[int]] = {}
    other = other_re()

    def add(cat: str, line: int) -> None:
        lines = out.setdefault(cat, [])
        if len(lines) < 5 and line not in lines:
            lines.append(line)

    for no, line in enumerate(text.splitlines(), 1):
        if len(line) > 20_000:
            line = line[:20_000]
        if any(rx.search(line) for rx in KEY_RES):
            add("ключ или токен", no)
        if privacy.has_card(line):
            add("номер карты", no)
        if any(rx.search(line) for rx in PASSWORD_RES):
            add("возможный пароль", no)
        if any(_iin_ok(m.group(0)) for m in IIN_RE.finditer(line)):
            add("ИИН", no)
        if any(rx.search(line) for rx in PHONE_RES):
            add("телефон", no)
        for m in EMAIL_RE.finditer(line):
            dom, tld = m.group(1).lower(), m.group(2).lower()
            if tld not in FILE_TLD and not EMAIL_SKIP.search(dom):
                add("e-mail", no)
                break
        if other and other.search(line):
            add(OTHER, no)
    return out


def js_imports(path: str, text: str) -> list[list]:
    """Импорты файла .ts/.tsx/.js: [номер строки, путь в хранилище без расширения]. Только относительные («./», «../»),
    от корня («/») и «@/», «~/» (корень или src/); пакеты не разбираются (их названия ловит проверка содержимого)."""
    if not path.lower().endswith(JS_EXT):
        return []
    base = posixpath.dirname(path)
    out = []
    for rx in JS_IMPORT_RES:
        for m in rx.finditer(text):
            spec = m.group(1).split("?")[0].strip()
            if spec.startswith(("./", "../")) or spec in (".", ".."):
                targets = [posixpath.normpath(posixpath.join(base, spec))]
            elif spec.startswith("/"):
                targets = [posixpath.normpath(spec.lstrip("/"))]
            elif spec.startswith(("@/", "~/")):
                targets = [posixpath.normpath(spec[2:]), posixpath.normpath("src/" + spec[2:])]
            else:
                continue
            line = text.count("\n", 0, m.start(1)) + 1
            for t in targets:
                if t and not t.startswith(".."):
                    item = [line, t]
                    if item not in out:
                        out.append(item)
    return sorted(out)


def _resolve(entries: dict, target: str) -> str | None:
    """Путь импорта → файл хранилища (с расширением, index, или .js вместо .ts)."""
    tries = [target] + [target + e for e in JS_EXT + (".json",)] + [f"{target}/index{e}" for e in JS_EXT]
    stem, ext = posixpath.splitext(target)
    if ext in (".js", ".jsx", ".mjs", ".cjs"):
        tries += [stem + e for e in (".ts", ".tsx", ".mts", ".cts")]
    return next((t for t in tries if t in entries), None)


def _blocking(d: dict, target: str) -> bool:
    """Исключённый модуль — часть другой системы или выкладка (по имени, по содержимому) либо исключён архитектором."""
    if d.get("hard", {}).get(target) in (OTHER_HARD, DEPLOY):
        return True
    if OTHER in (d.get("findings", {}).get(target) or {}):
        return True
    return _covered(target, list((d.get("exclude") or {}).keys()))


def links(d: dict, paths: list[str]) -> list[dict]:
    """Код копии импортирует то, что в копию не идёт: файл, строка, куда, причина, блокер ли."""
    inside = set(paths)
    out = []
    for path in paths:
        for line, target in d.get("imports", {}).get(path) or []:
            hit = _resolve(d["entries"], target)
            if hit and hit not in inside:
                out.append({"file": path, "line": line, "target": hit, "why": _reason(d, hit),
                            "blocker": _blocking(d, hit)})
    return out


def links_text(items: list[dict], blockers_only: bool = False) -> str:
    rows = [f"- {x['file']} (строка {x['line']}) → {x['target']} — {x['why']}"
            + (" — БЛОКЕР" if x["blocker"] and not blockers_only else "")
            for x in items if x["blocker"] or not blockers_only]
    text = "\n".join(rows) or "нет"
    return text if len(text) <= 20_000 else text[:20_000] + "\n…[обрезано]"


def suspects(paths: list[str]) -> list[str]:
    """Возможные скрипты выкладки и резервного копирования (не жёстко — решает архитектор)."""
    return [p for p in paths if any(x.lower() in SUSPECT_DIRS for x in p.split("/")[:-1])
            or SUSPECT_NAME_RE.search(p.split("/")[-1])]


# ================================================================ состояние импорта (закрытая папка ядра)
def _path(iid: str) -> Path:
    return S.STATE / "import" / f"{iid}.json"


def load(iid: str) -> dict:
    p = _path(iid)
    return json.loads(p.read_text()) if p.exists() else {}


def save(iid: str, data: dict) -> None:
    p = _path(iid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(p)


def parse_source(ref: str | None) -> tuple[str, str] | str:
    """Источник копии: ("sha", 40 знаков) или ("branch", имя). Иначе — текст отказа."""
    ref = (ref or "").strip().rstrip(".!")
    if ref.startswith("refs/heads/"):
        ref = ref[len("refs/heads/"):]
    if not ref:
        return SOURCE_HINT
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return "sha", ref.lower()
    if re.fullmatch(r"[0-9a-fA-F]{7,39}", ref) and not re.fullmatch(r"[0-9]+", ref):
        return "Нужен полный SHA коммита (40 знаков), а не сокращённый. " + SOURCE_HINT
    if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", ref) and ".." not in ref and "//" not in ref
            and not ref.endswith((".lock", "/", "."))):
        return "branch", ref
    return f"«{ref[:40]}» — не похоже на имя ветки или SHA. " + SOURCE_HINT


def target(name: str | None = None) -> repos.Repo | None:
    """Хранилище копии: названное (из списка, закрытое) или единственное закрытое в списке."""
    private = repos.private_repos()
    if name:
        return next((r for r in private if name.lower() in (r.short.lower(), r.name.lower())), None)
    return private[0] if len(private) == 1 else None


def work_repo() -> repos.Repo:
    """Где лежат снимки импорта для архитекторов — локальная копия хранилища копии (служебные ссылки, не GitHub)."""
    st = ctx().store
    r = repos.get(st.get("import_target") or "")
    return r or target() or repos.default()


def verified_sha(st, r: repos.Repo) -> str | None:
    """Коммит проверенной архитекторами и отправленной копии CRM в этом хранилище (или None)."""
    return st.get(f"import_verified:{r.name}")


def _git(r: repos.Repo, *args: str, env: dict | None = None, input: bytes | None = None, timeout: int = 300) -> bytes:
    return gitops.git(*args, repo=gitops.repo(r), env=env if env is not None else r.git_env(), input=input,
                      timeout=timeout)


# ================================================================ команда «импорт CRM»
@DBOS.step()
def step_import_start(text: str, update_id: int) -> dict:
    st = ctx().store
    m = IMPORT_RE.match(text or "")
    if ctx().is_stopped():
        return {"ok": False, "reason": "Сейчас действует «СТОП». Отправьте /go, затем «импорт CRM»."}
    crm = repos.crm()
    tgt = target(m.group(1) if m else None)
    if not crm:
        return {"ok": False, "reason": "Хранилище CRM не задано в настройке STRONG (STRONG_CRM_REPO). "
                                       "Напишите Claude: «нужны шаги для закрытого хранилища»."}
    if not S.IMPORT_EXCLUDE:
        return {"ok": False, "reason": "Не задан список других систем, части которых нельзя копировать из CRM "
                                       "(STRONG_IMPORT_EXCLUDE). Без него копия не делается. Напишите Claude: "
                                       "«нужны шаги для ключей закрытого хранилища»."}
    source = parse_source(m.group(2) if m else None)
    if isinstance(source, str):
        return {"ok": False, "reason": source}
    if not tgt:
        return {"ok": False, "reason": "Нет закрытого хранилища для копии CRM в настройке STRONG (STRONG_REPOS). "
                                       "Напишите Claude: «нужны шаги для закрытого хранилища»."}
    missing = [n for n, r in ((repos.CRM_TOKEN, crm), (tgt.token_name, tgt)) if not r.token()]
    if missing:
        return {"ok": False, "reason": "Не введены ключи: " + ", ".join(missing) + ". Напишите Claude: «нужны шаги "
                                       "для ключей закрытого хранилища» — ключи вводятся только через strong-secrets."}
    active = st.get("import_active")
    if active and (st.card(active).get("status") in ("идёт",)):
        return {"ok": False, "reason": f"Копия CRM уже делается ({active}). Сообщу, когда будет готово."}
    done = verified_sha(st, tgt)
    if done and not (m and m.group(3)):
        pr = st.get(f"import_pr:{tgt.name}") or ""
        return {"ok": False, "reason": f"Копия CRM в {tgt.short} уже сделана и проверена: {pr}. Сделать заново — "
                                       f"«импорт CRM из {source[1]} заново»."}
    n = int(st.get("import_seq") or 0) + 1
    iid = f"I-{n:03d}"
    st.set("import_seq", n)
    st.set("import_active", iid)
    st.set("import_target", tgt.name)
    st.card_update(iid, status="идёт", target=tgt.name, crm=crm.name, update_id=update_id, created=int(time.time()),
                   source_kind=source[0], source=source[1])
    st.log(iid, "копия CRM начата", target=tgt.name, source=source[1])
    return {"ok": True, "iid": iid, "target": tgt.short, "source": source[1]}


def start(iid: str) -> None:
    with SetWorkflowID(f"import-{iid}"):
        DBOS.start_workflow(import_flow, iid)


# ================================================================ шаги
@DBOS.step()
def step_import_fetch(iid: str) -> dict:
    """Состояние CRM на ветке или коммите, который указал владелец, без истории (ключ «только чтение» — только для
    адреса CRM) и вершина main хранилища."""
    st = ctx().store
    card = st.card(iid)
    tgt, crm = repos.get(card["target"]), repos.crm()
    if not tgt or not crm or crm.name != card["crm"]:
        return {"ok": False, "why": "настройка хранилищ изменилась — начните заново «импорт CRM»"}
    src_kind, source = card.get("source_kind") or "", card.get("source") or ""
    if parse_source(source) != (src_kind, source):
        return {"ok": False, "why": "источник копии не указан — " + SOURCE_HINT}
    if not gitops.github(crm).info().get("default_branch"):
        return {"ok": False, "why": "ключ CRM не открывает хранилище CRM (GitHub не ответил) — проверьте ключ"}
    try:
        gitops.fetch(tgt)
        main = gitops.rev("origin/main", tgt)
    except gitops.GitError:
        return {"ok": False, "why": f"в хранилище {tgt.short} нет ветки main — создайте его с файлом README"}
    src = f"refs/heads/{source}" if src_kind == "branch" else source
    try:
        _git(tgt, "fetch", "-q", "--no-tags", "--depth", "1", crm.remote, f"+{src}:{REF}/{iid}-crm",
             env=crm.git_env())
        crm_sha = _git(tgt, "rev-parse", "--verify", f"{REF}/{iid}-crm^{{commit}}").decode().strip()
    except gitops.GitError as e:
        ctx().event("import_fetch_error", iid=iid, error=str(e)[:300])
        what = "ветки" if src_kind == "branch" else "коммита"
        return {"ok": False, "why": f"не удалось взять код CRM из {what} «{source}» ключом «только чтение» — "
                                    "проверьте имя ветки или SHA"}
    if src_kind == "sha" and crm_sha != source:
        return {"ok": False, "why": f"GitHub вернул другой коммит CRM, чем указан ({crm_sha[:12]}), — копия не сделана"}
    entries = {}
    raw = _git(tgt, "ls-tree", "-r", "-z", "--long", crm_sha).decode(errors="replace")
    for item in raw.split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        mode, kind, obj, size = meta.split()
        entries[path] = [mode, kind, obj, int(size) if size.isdigit() else 0]
    save(iid, {"target": tgt.name, "crm": crm.name, "source_kind": src_kind, "source": source, "crm_sha": crm_sha,
               "main_sha": main,
               "when": int(time.time()), "entries": entries})
    st.log(iid, "код CRM взят без истории", files=len(entries), source=source, crm_sha=crm_sha, main=main[:12])
    return {"ok": True, "files": len(entries)}


def _blobs(r: repos.Repo, oids: list[str]):
    """Содержимое объектов по одному (git cat-file --batch): память ядра не растёт с размером CRM."""
    p = subprocess.Popen(["git", "-C", str(gitops.repo(r)), "cat-file", "--batch"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        for oid in oids:
            p.stdin.write(f"{oid}\n".encode())
            p.stdin.flush()
            head = p.stdout.readline().split()
            if len(head) < 3 or head[1] == b"missing":
                yield oid, b""
                continue
            data = p.stdout.read(int(head[2]))
            p.stdout.read(1)
            yield oid, data
    finally:
        p.stdin.close()
        p.stdout.close()
        p.wait(timeout=60)


@DBOS.step()
def step_import_scan(iid: str) -> dict:
    st = ctx().store
    d = load(iid)
    tgt = repos.get(d["target"])
    hard, soft, findings, binary, imports = {}, {}, {}, [], {}
    check = []
    for path, (mode, kind, oid, size) in d["entries"].items():
        rule = name_rule(path, mode, size)
        if rule and rule[0] == "hard":
            hard[path] = rule[1]
            continue
        if rule:
            soft[path] = rule[1]
        if kind != "blob":
            hard[path] = "не файл"
            continue
        if size > MAX_SCAN:
            soft.setdefault(path, "больше 5 МБ — содержимое не проверить")
            continue
        check.append((path, oid))
    by_oid: dict[str, list[str]] = {}
    for path, oid in check:
        by_oid.setdefault(oid, []).append(path)
    for oid, data in _blobs(tgt, list(by_oid)):
        if b"\0" in data[:8000]:
            binary += by_oid[oid]
            continue
        text = data.decode("utf-8", errors="replace")
        f = scan_text(text)
        for path in by_oid[oid]:
            if f:
                findings[path] = f
            imp = js_imports(path, text)
            if imp:
                imports[path] = imp
    d.update(hard=hard, soft=soft, findings=findings, binary=sorted(binary), imports=imports)
    save(iid, d)
    cats: dict[str, int] = {}
    for f in findings.values():
        for c in f:
            cats[c] = cats.get(c, 0) + 1
    st.log(iid, "проверка списка и содержимого", hard=len(hard), soft=len(soft), findings=cats, binary=len(binary),
           imports=len(imports))
    return {"hard": len(hard), "soft": len(soft), "findings": len(findings)}


def _covered(path: str, items: list[str]) -> bool:
    return any(path == x or (x.endswith("/") and path.startswith(x)) for x in items)


def candidates(d: dict) -> list[str]:
    """Что пойдёт в копию: всё, кроме исключённого по имени (данные — если архитектор не оставил), файлов с находками
    (если архитектор не оставил; ключи и карты — никогда) и исключённого архитекторами."""
    keep, exclude = d.get("keep") or [], list((d.get("exclude") or {}).keys())
    out = []
    for path in d["entries"]:
        if path in d.get("hard", {}) or _covered(path, exclude):
            continue
        f = d.get("findings", {}).get(path) or {}
        if any(c in HARD for c in f):
            continue
        if (path in d.get("soft", {}) or f) and path not in keep:
            continue
        out.append(path)
    return sorted(out)


@DBOS.step()
def step_import_review(iid: str, review: dict) -> dict:
    """Решение архитектора по списку и находкам. Оставить можно только данные и файлы с находками вида «возможный
    пароль», ИИН, телефон, e-mail, упоминание другой системы — не ключи, не карты и не исключённое по имени как «никогда»."""
    st = ctx().store
    d = load(iid)
    keep = []
    refused = []
    binary = set(d.get("binary") or [])
    for p in review.get("keep") or []:
        p = p.strip()
        f = d.get("findings", {}).get(p) or {}
        soft = d.get("soft", {}).get(p)
        unchecked = bool(soft) and (p in binary or soft.startswith("больше"))   # содержимое не проверено
        if p in d["entries"] and p not in d.get("hard", {}) and not any(c in HARD for c in f) and not unchecked:
            if soft or f:                     # остальное и так идёт в копию
                keep.append(p)
        else:
            refused.append(p)
    exclude = dict(d.get("exclude") or {})
    for p in review.get("exclude") or []:
        p = p.strip().lstrip("/")
        if p:
            exclude[p] = "архитектор Claude"
    d.update(keep=sorted(set(keep)), exclude=exclude, review_notes=(review.get("notes") or "")[:600])
    save(iid, d)
    st.log(iid, "решение архитектора по списку", keep=len(keep), exclude=len(review.get("exclude") or []),
           refused=refused[:20])
    return {"files": len(candidates(d)), "refused": len(refused)}


@DBOS.step()
def step_import_exclude(iid: str, verdicts: dict) -> int:
    """Круг проверки: пути, которые архитекторы велели убрать, исключаются (новых «оставить» здесь нет)."""
    st = ctx().store
    d = load(iid)
    exclude = dict(d.get("exclude") or {})
    n = 0
    for who, v in verdicts.items():
        for p in v.get("exclude") or []:
            p = p.strip().lstrip("/")
            if p and p not in exclude:
                exclude[p] = f"проверка копии ({'GPT' if who == 'gpt' else 'Claude'})"
                n += 1
    d["exclude"] = exclude
    save(iid, d)
    st.log(iid, "исключено по проверке копии", n=n)
    return n


def _tree(r: repos.Repo, d: dict, paths: list[str], base: str | None, iid: str, text_only: bool) -> str:
    """Дерево из файлов CRM (blob-объекты уже в локальной копии), поверх base (main хранилища) или пустое."""
    idx = S.STATE / "import" / f"{iid}.index"
    idx.parent.mkdir(parents=True, exist_ok=True)
    env = {"GIT_INDEX_FILE": str(idx)}
    idx.unlink(missing_ok=True)
    if base:
        _git(r, "read-tree", base, env=env)
    else:
        _git(r, "read-tree", "--empty", env=env)
    binary = set(d.get("binary") or [])
    lines = []
    for p in paths:
        mode, _, oid, size = d["entries"][p]
        if text_only and (p in binary or size > MAX_SNAPSHOT_FILE):
            continue
        lines.append(f"{mode} {oid}\t{p}")
    if lines:
        _git(r, "update-index", "--add", "--replace", "--index-info", env=env,
             input=("\n".join(lines) + "\n").encode())
    tree = _git(r, "write-tree", env=env).decode().strip()
    idx.unlink(missing_ok=True)
    return tree


@DBOS.step()
def step_import_snapshot(iid: str, tag: str) -> str:
    """Снимок для архитекторов (только локально, служебная ссылка): текстовые файлы до 1 МБ из кандидатов копии."""
    d = load(iid)
    r = repos.get(d["target"])
    paths = candidates(d)
    if tag == "review":                       # на решение — ещё и файлы с находками (кроме ключей и карт)
        paths = sorted(set(paths) | {p for p, f in d.get("findings", {}).items()
                                     if not any(c in HARD for c in f) and p not in d.get("hard", {})
                                     and p not in d.get("soft", {})})
    tree = _tree(r, d, paths, None, iid, text_only=True)
    env = dict(gitops.AUTHOR, GIT_AUTHOR_DATE=f"{d['when']} +0500", GIT_COMMITTER_DATE=f"{d['when']} +0500")
    sha = _git(r, "commit-tree", tree, "-m", f"снимок копии CRM для проверки ({iid}, {tag})", env=env).decode().strip()
    _git(r, "update-ref", f"{REF}/{iid}-{tag}", sha)
    d.setdefault("snapshots", {})[tag] = sha
    save(iid, d)
    return sha


def _listing(d: dict, paths: list[str]) -> str:
    dirs: dict[str, int] = {}
    for p in paths:
        k = "/".join(p.split("/")[:2]) if "/" in p else "(корень)"
        dirs[k] = dirs.get(k, 0) + 1
    out = ["Папки копии (файлов): " + ", ".join(f"{k} {v}" for k, v in sorted(dirs.items()))]
    body = "\n".join(paths)
    out.append("Файлы копии:\n" + (body if len(body) <= LIST_CHARS else body[:LIST_CHARS] + "\n…[список обрезан]"))
    return "\n".join(out)


def _findings_text(d: dict) -> str:
    rows = []
    for p, f in sorted(d.get("findings", {}).items()):
        rows.append(f"- {p}: " + "; ".join(f"{c} (строки {', '.join(map(str, ls))})" for c, ls in f.items()))
    text = "\n".join(rows) or "нет"
    return text if len(text) <= LIST_CHARS else text[:LIST_CHARS] + "\n…[обрезано]"


def arch_prompt(iid: str, purpose: str, spec: dict) -> tuple[str, str, str | None]:
    from . import prompts
    d = load(iid)
    if purpose == "import_review":
        sha = d.get("snapshots", {}).get("review")
        cand = candidates(d)
        return prompts.import_review_prompt(d["crm"], d["target"], S.IMPORT_EXCLUDE, len(d["entries"]), d.get("hard", {}),
                                            d.get("soft", {}), _findings_text(d), d.get("binary") or [],
                                            links=links_text(links(d, cand)),
                                            suspects="\n".join(suspects(cand)[:500])), \
            "import_review", sha
    sha = d.get("snapshots", {}).get(f"final{spec['round']}")
    cand = candidates(d)
    inside = set(cand)
    excluded = {p: why for p, why in d.get("hard", {}).items()}
    excluded.update({p: why for p, why in d.get("soft", {}).items() if p not in (d.get("keep") or [])})
    excluded.update({p: why for p, why in (d.get("exclude") or {}).items()})
    for p, f in d.get("findings", {}).items():
        if p not in inside and p not in excluded:
            excluded[p] = "находка: " + ", ".join(f)
    return prompts.import_verdict_prompt(d["crm"], d["target"], S.IMPORT_EXCLUDE, _listing(d, cand), excluded,
                                         _findings_text(d), d.get("review_notes", ""), spec["round"],
                                         links=links_text(links(d, cand))), \
        "import_verdict", sha


@DBOS.step()
def step_import_push(iid: str) -> dict:
    """Перед отправкой: «СТОП» нет, вид хранилища по API — закрыто. Коммит поверх main хранилища (история CRM не
    переносится), ветка import, PR владельцу. Повтор после сбоя даёт тот же коммит (дата фиксирована)."""
    st = ctx().store
    d = load(iid)
    r = repos.get(d["target"])
    if ctx().is_stopped():
        return {"ok": False, "why": "stopped"}
    if not r or r.visibility != "private" or r.read_only:
        return {"ok": False, "why": "хранилище копии не закрытое по настройке"}
    block = [x for x in links(d, candidates(d)) if x["blocker"]]
    if block:                                  # код копии тянет часть другой системы или выкладку — решает архитектор
        st.log(iid, "отправка остановлена", why="импорт исключённого", files=sorted({x["file"] for x in block})[:20])
        return {"ok": False, "why": "код копии импортирует исключённые модули (часть другой системы или выкладка) — "
                                    "блокер до решения архитектора:\n" + links_text(block)[:1500]}
    vis = gitops.github(r).visibility()
    if vis != "private":
        st.log(iid, "отправка запрещена", why="вид хранилища", visibility=vis)
        return {"ok": False, "why": f"хранилище {r.short} по ответу GitHub — {vis}, а нужно закрытое: "
                                    "копия не отправлена"}
    gitops.writable(r)
    paths = candidates(d)
    tree = _tree(r, d, paths, d["main_sha"], iid, text_only=False)
    env = dict(gitops.AUTHOR, GIT_AUTHOR_DATE=f"{d['when']} +0500", GIT_COMMITTER_DATE=f"{d['when']} +0500")
    msg = (f"Копия CRM {d['crm'].split('/')[-1]}: состояние без истории ({iid})\n\n"
           f"Источник: {_source_line(d)}.\n"
           f"Файлов: {len(paths)}. Без .git, .github, файлов с секретами, данных и частей других систем.")
    commit = _git(r, "commit-tree", tree, "-p", d["main_sha"], "-m", msg, env=env).decode().strip()
    branch = gitops.IMPORT_BRANCH
    current = gitops.remote_sha(branch, r)
    if current and current != commit:
        return {"ok": False, "why": f"ветка {branch} в {r.short} уже есть и отличается — удалите её или влейте, "
                                    "затем «импорт CRM заново»"}
    if not current:
        if ctx().is_stopped():
            return {"ok": False, "why": "stopped"}
        _git(r, "push", "-q", f"--force-with-lease=refs/heads/{branch}:", "origin", f"{commit}:refs/heads/{branch}",
             timeout=900)
    excluded = sorted(set(d["entries"]) - set(paths))
    report = report_text(d, paths, iid)
    (_path(iid).with_suffix(".md")).write_text(report)                # полный отчёт — у ядра
    pr = gitops.github(r).create_pr(branch, "main", f"Копия CRM без истории ({iid})", _cap(report))
    st.set(f"import_verified:{r.name}", commit)
    st.set(f"import_pr:{r.name}", pr)
    record = {"iid": iid, "crm": d["crm"], "source": d.get("source"), "crm_sha": d["crm_sha"], "commit": commit,
              "pr": pr, "files": len(paths), "excluded": len(excluded), "date": time.strftime("%Y-%m-%d")}
    st.set(f"import_record:{r.name}", json.dumps(record, ensure_ascii=False))
    _remember(st, r, record)
    st.card_update(iid, status="готов", sha=commit, pr=pr, files=len(paths), excluded=len(excluded))
    st.log(iid, "копия CRM отправлена", sha=commit[:12], pr=pr, files=len(paths), excluded=len(excluded))
    return {"ok": True, "pr": pr, "files": len(paths), "excluded": len(excluded), "sha": commit}


def _source_line(d: dict) -> str:
    what = "ветка" if d.get("source_kind") == "branch" else "коммит"
    return f"{d['crm']}, {what} {d.get('source')}, коммит {d['crm_sha']}"


def _reason(d: dict, path: str) -> str:
    """Почему файл не перенесён (вид находки, без значений)."""
    if path in d.get("hard", {}):
        return d["hard"][path]
    by = next((who for x, who in (d.get("exclude") or {}).items() if _covered(path, [x])), None)
    if by:
        return f"исключил {by}"
    f = d.get("findings", {}).get(path) or {}
    kinds = [c for c in f if c in HARD] or list(f)
    parts = [d["soft"][path]] if path in d.get("soft", {}) else []
    parts += [f"найдено: {', '.join(kinds)}"] if kinds else []
    return "; ".join(parts) or "не перенесено"


def _lines(nums: list[int]) -> str:
    return ", ".join(map(str, nums[:12])) + (" …" if len(nums) > 12 else "")


def report_text(d: dict, paths: list[str], iid: str) -> str:
    """Отчёт импорта: источник (SHA), что не перенесено и почему, что нашёл сканер (вид и строки, без значений), что
    оставил архитектор. Для проверки Claude-архитектором содержимого хранилища после импорта."""
    keep = set(paths)
    excluded = sorted(set(d["entries"]) - keep)
    out = [f"Копия CRM ({iid}): состояние кода без истории изменений.", "",
           f"Источник: {_source_line(d)}.", f"Основа ветки import: main хранилища, коммит {d['main_sha']}.", "",
           f"Файлов в копии: {len(paths)}. Не перенесено: {len(excluded)}.",
           "Проверено до отправки: ключи и токены, номера карт, пароли, ИИН, телефоны, e-mail, другие системы, "
           "механизмы выкладки, импорты исключённого в коде; "
           "оба архитектора приняли копию.", "", "## Не перенесено (имя — причина)"]
    out += [f"- {p} — {_reason(d, p)}" for p in excluded] or ["- ничего"]
    out += ["", "## Найдено сканером (вид — номера строк; значения не записываются)"]
    found = sorted(d.get("findings", {}).items())
    for p, f in found:
        state = "в копии (оставил архитектор)" if p in keep else "не перенесено"
        out.append(f"- {p} — " + "; ".join(f"{c}: строки {_lines(n)}" for c, n in f.items()) + f" — {state}")
    if not found:
        out.append("- ничего")
    out += ["", f"## Найдено сканером: {LINK} (код копии ссылается на неперенесённый файл)"]
    lt = links_text(links(d, paths))
    out += [lt if lt != "нет" else "- ничего"]
    kept = sorted(set(d.get("keep") or []) & keep)
    out += ["", "## Оставлено архитектором после проверки"] + ([f"- {p}" for p in kept] or ["- ничего"])
    if d.get("binary"):
        out += ["", "## Двоичные файлы (содержимое не проверяется сканером)"]
        out += [f"- {p} — {'в копии' if p in keep else 'не перенесено'}" for p in d["binary"]]
    out += ["", "Вливает только владелец (STRONG MERGE)."]
    return "\n".join(out) + "\n"


def _cap(text: str, limit: int = 60_000) -> str:
    """PR GitHub — до 65 536 знаков: длинный отчёт обрезается по строкам с пометкой (полный — у ядра)."""
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    return cut + "\n- … (отчёт обрезан по размеру PR; полный — у ядра, /var/lib/strong/core/import)\n"


def _remember(st, r: repos.Repo, rec: dict) -> None:
    """Источник копии — в память проектов этого хранилища (идущих); новые проекты видят его в файле памяти."""
    from . import projects
    text = (f"Копия CRM {rec['iid']}: источник {rec['crm']} {rec['source']} (коммит {rec['crm_sha']}); "
            f"копия {rec['commit']} в ветке import, PR {rec['pr']}; файлов {rec['files']}, не перенесено "
            f"{rec['excluded']}.")
    for p in st.projects():
        if p["repo"] == r.name and p["status"] not in ("отменён", "готов", "ошибка", "истекло"):
            projects.remember(st, p["id"], "копия CRM", text, f"ядро (импорт {rec['iid']})")


@DBOS.step()
def step_import_end(iid: str, status: str, text: str) -> None:
    st = ctx().store
    if st.card(iid).get("status") == "идёт":
        st.card_update(iid, status=status)
    st.log(iid, status, note=text[:300])
    chat = ctx().owner_chat()
    if chat:
        ctx().tg.send(chat, text)


def _summary(d: dict) -> str:
    groups: dict[str, int] = {}
    for why in d.get("hard", {}).values():
        groups[why] = groups.get(why, 0) + 1
    for p, why in d.get("soft", {}).items():
        if p not in (d.get("keep") or []):
            groups[why.split(" (")[0]] = groups.get(why.split(" (")[0], 0) + 1
    return "; ".join(f"{k} — {v}" for k, v in sorted(groups.items(), key=lambda x: -x[1])[:8])


@DBOS.step()
def step_import_info(iid: str) -> str:
    return _summary(load(iid))


@DBOS.step()
def step_import_source(iid: str) -> str:
    return _source_line(load(iid))


STOPPED = "{iid}: копия CRM остановлена («СТОП»), в GitHub ничего не ушло. Начать заново — «импорт CRM»."


def _arch_failed(iid: str, res: str) -> str:
    """Архитектор не ответил («error» — владельцу уже сказано) или «СТОП»: импорт закрыт, можно начать заново."""
    if res == "stopped":
        step_import_end(iid, "остановлен", STOPPED.format(iid=iid))
    else:
        step_import_end(iid, "ошибка", f"{iid}: копия CRM не сделана, в GitHub ничего не ушло. Начать заново — "
                                      "«импорт CRM».")
    return res


@DBOS.workflow()
def import_flow(iid: str) -> str:
    from . import launch
    f = step_import_fetch(iid)
    if not f["ok"]:
        step_import_end(iid, "ошибка", f"{iid}: копия CRM не сделана — {f['why']}.")
        return "error"
    step_import_scan(iid)
    step_import_snapshot(iid, "review")
    rev = launch.arch(iid, "claude", "import_review", 1, {})
    if isinstance(rev, str):
        return _arch_failed(iid, rev)
    step_import_review(iid, rev)
    for rnd in (1, 2):
        step_import_snapshot(iid, f"final{rnd}")
        verdicts = {}
        for who in ("gpt", "claude"):
            v = launch.arch(iid, who, "import_verdict", rnd, {"round": rnd})
            if isinstance(v, str):
                return _arch_failed(iid, v)
            verdicts[who] = v
        if all(v["verdict"] == "ПРИНЯТЬ" for v in verdicts.values()):
            break
        if rnd == 2 or step_import_exclude(iid, verdicts) == 0:
            remarks = "; ".join(f"{'GPT' if w == 'gpt' else 'Claude'}: {r[:200]}" for w, v in verdicts.items()
                                for r in v.get("remarks") or [])[:900]
            step_import_end(iid, "блокер", f"{iid}: архитекторы не приняли копию CRM — в GitHub ничего не ушло.\n"
                                          f"{remarks}\nВарианты: уточните, что исключить, сообщением Claude-"
                                          "архитектору; или «импорт CRM заново».")
            return "blocked"
    p = step_import_push(iid)
    if not p["ok"]:
        if p["why"] == "stopped":
            step_import_end(iid, "остановлен", STOPPED.format(iid=iid))
            return "stopped"
        step_import_end(iid, "блокер", f"{iid}: копия CRM не отправлена — {p['why']}.")
        return "blocked"
    step_import_end(iid, "готов", "\n".join([
        f"Копия CRM готова ✅ ({iid}): PR {p['pr']}",
        f"Источник: {step_import_source(iid)}.",
        f"Перенесено файлов: {p['files']}. Не перенесено: {p['excluded']} — {step_import_info(iid)}.",
        "Оба архитектора проверили копию на ключи, пароли, личные данные и части других систем. Что не перенесено — "
        "списком в PR.",
        "Влить — через STRONG MERGE, когда сочтёте нужным. Этап 1 проекта может начаться от ветки import."]))
    return "done"
