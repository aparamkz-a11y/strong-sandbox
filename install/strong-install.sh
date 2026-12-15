#!/usr/bin/env bash
# STRONG · ЗАПУСК-1 · установщик. Запускается от root ровно с одним аргументом — полным SHA коммита.
#
#   bash strong-install.sh <40 знаков SHA>
#
# Что делает (и печатает это перед началом):
#   1. Ставит пакеты Ubuntu: python3-venv, bubblewrap, socat, sqlite3, fonts-dejavu-core,
#      libreoffice-calc-nogui — пересчёт формул в книгах Excel результата «работы» (больше ничего).
#   2. Скачивает репозиторий ровно этого коммита в /opt/strong/src (каталог root) и сверяет SHA.
#      Если этот файл отличается от установщика в коммите — запускает установщик из коммита.
#   3. Создаёт пользователей ролей без входа, sudo и docker; папки с явными правами.
#   4. Ставит закреплённые программы: Claude Code и Codex (сверка sha256), Python-окружения
#      ядра, Hermes, голоса и файлов Excel/Word/PDF (только пакеты с проверкой хешей), модель whisper
#      (сверка sha256).
#   5. Пишет системные файлы: юниты systemd, правило polkit, правила сети nftables, профиль
#      AppArmor для bwrap, управляемые настройки Claude Code ролей, настройки прокси и ядра.
#   6. Файл подкачки 2 ГБ, если подкачки нет (замер памяти — в отчёте ЗАПУСК-1).
#   7. Включает сетевые правила и прокси. Ядро, Hermes и роли НЕ запускает: это делает
#      strong-secrets после ввода ключей владельцем.
#   8. Запускает strong-selftest base.
# Повторный запуск безопасен: ничего не удаляет из данных и секретов, не меняет введённые ключи.
# Секретов не читает и не печатает. Другие системы владельца на сервере не трогает.
set -euo pipefail
umask 022
export LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive

REPO_URL="https://github.com/aparamkz-a11y/strong-sandbox.git"
REPO_NAME="aparamkz-a11y/strong-sandbox"
CLAUDE_VER="2.1.337"
CLAUDE_URL="https://downloads.claude.ai/claude-code-releases/${CLAUDE_VER}/linux-x64/claude"
CLAUDE_SHA256="e102f5752019657477a0f39f9c8eed2bab7bf99e6adbbe4be10f939a8990e282"
CODEX_VER="rust-v0.174.0"
CODEX_URL="https://github.com/openai/codex/releases/download/${CODEX_VER}/codex-x86_64-unknown-linux-musl.tar.gz"
CODEX_SHA256="f724403204e9c42ce4d4f7d4a3de15b1d7aadb267cd0dd86e1f8d6e6da54aca1"
WHISPER_REPO="Systran/faster-whisper-small"
WHISPER_REV="536b0662742c02347bc0e980a01041f333bce120"
WHISPER_FILES=(
  "config.json b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828"
  "model.bin 3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671"
  "tokenizer.json fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"
  "vocabulary.txt 34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"
)
SWAP_FILE=/swap.strong
SWAP_MB=2048

OPT=/opt/strong
SRC=$OPT/src
VAR=/var/lib/strong
ETC=/etc/strong
LOGD=/var/log/strong
SLOTS=(exec1 exec2 exec3 arch-claude arch-gpt voice scout)
ROLE_USERS=(strong-exec1 strong-exec2 strong-exec3 strong-arch-claude strong-arch-gpt strong-voice strong-scout)
ALL_USERS=(strong-core strong-hermes strong-proxy "${ROLE_USERS[@]}")

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   ✅ %s\n' "$*"; }
fail() { printf '\n\033[31m❌ ОСТАНОВЛЕНО: %s\033[0m\n' "$*" >&2; exit 1; }
retry() { local n; for n in 1 2 3 4 5; do "$@" && return 0; echo "   повтор $n из 5…"; sleep $((n * 5)); done; return 1; }

# ---------------------------------------------------------------- 0. проверки до изменений
[ "$(id -u)" = 0 ] || fail "нужен root"
SHA="${1:-}"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || fail "первый аргумент — полный SHA коммита (40 знаков 0-9a-f)"
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = "24.04" ] || fail "ожидается Ubuntu 24.04, здесь ${PRETTY_NAME:-?}"
[ "$(uname -m)" = x86_64 ] || fail "ожидается x86_64"
[ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] || fail "нужна cgroup v2"
python3 -I -c 'import sqlite3,sys; sys.exit(sqlite3.sqlite_version_info < (3,42,0))' || fail "SQLite < 3.42"

if [ "${STRONG_INSTALL_REEXEC:-}" != 1 ]; then
  say "STRONG · ЗАПУСК-1 · установщик для коммита $SHA"
  cat <<EOF
Что будет изменено на сервере:
  • пакеты Ubuntu: python3-venv bubblewrap socat sqlite3 fonts-dejavu-core libreoffice-calc-nogui
  • /opt/strong — код STRONG этого коммита, Claude Code $CLAUDE_VER, Codex $CODEX_VER,
    окружения Python (ядро, Hermes, голос, файлы Excel/Word/PDF), модель расшифровки голоса (whisper small)
  • пользователи без входа и без sudo: ${ALL_USERS[*]}
  • папки /var/lib/strong, /var/log/strong, /etc/strong (секреты — /etc/strong/secrets, root 600)
  • /etc/systemd/system/strong-*.service, /etc/polkit-1/rules.d/50-strong.rules,
    /etc/apparmor.d/bwrap-strong, таблица nftables «inet strong» (касается только пользователей STRONG)
  • /etc/cron.deny и /etc/at.deny: запрет cron и at для пользователей ролей
  • файл подкачки $SWAP_FILE на $SWAP_MB МБ, если подкачки нет
  • права папки /home/strong-build → 700 (роли её не видят)
  • /usr/local/sbin: strong-secrets, strong-selftest, strong-kill
Не трогает: другие программы, сайты и данные сервера, введённые ключи, базу ядра.
Начинаю через 10 секунд. Отменить — Ctrl+C.
EOF
  sleep 10
fi

# ---------------------------------------------------------------- 1. пакеты
say "1/9 Пакеты Ubuntu"
need=()
for p in python3-venv python3-pytest bubblewrap socat sqlite3 git curl ca-certificates nftables fonts-dejavu-core \
         libreoffice-calc-nogui; do
  dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || need+=("$p")
done
if [ ${#need[@]} -gt 0 ]; then
  retry apt-get update -q
  retry apt-get install -y -q --no-install-recommends "${need[@]}"
fi
ok "пакеты на месте"

# ---------------------------------------------------------------- 2. код ровно этого коммита
say "2/9 Код STRONG, коммит $SHA"
WORK=$(mktemp -d /root/.strong-install.XXXXXX)
trap 'rm -rf "$WORK" ${STRONG_INSTALL_PARENT_WORK:+"$STRONG_INSTALL_PARENT_WORK"}' EXIT
git -c init.defaultBranch=main init -q "$WORK/repo"
retry git -C "$WORK/repo" -c protocol.version=2 fetch -q --depth 1 "$REPO_URL" "$SHA"
GOT=$(git -C "$WORK/repo" rev-parse FETCH_HEAD)
[ "$GOT" = "$SHA" ] || fail "получен коммит $GOT вместо $SHA"
git -C "$WORK/repo" -c advice.detachedHead=false checkout -q FETCH_HEAD
[ "$(git -C "$WORK/repo" rev-parse HEAD)" = "$SHA" ] || fail "SHA не совпал после checkout"
ok "SHA совпадает"
if [ "${STRONG_INSTALL_REEXEC:-}" != 1 ] && ! cmp -s "$0" "$WORK/repo/install/strong-install.sh"; then
  echo "   Этот файл отличается от установщика в коммите — запускаю установщик из коммита."
  cp "$WORK/repo/install/strong-install.sh" "$WORK/strong-install.sh"
  trap - EXIT
  STRONG_INSTALL_REEXEC=1 STRONG_INSTALL_PARENT_WORK="$WORK" exec bash "$WORK/strong-install.sh" "$SHA"
fi
mkdir -p "$OPT"; chown root:root "$OPT"; chmod 755 "$OPT"
rm -rf "$OPT/src.new"
git -C "$WORK/repo" archive --format=tar HEAD | (mkdir "$OPT/src.new" && tar -x -C "$OPT/src.new" --no-same-owner)
printf '%s\n' "$SHA" > "$OPT/src.new/.strong-commit"
chown -R root:root "$OPT/src.new"
find "$OPT/src.new" -type d -exec chmod 755 {} +
find "$OPT/src.new" -type f -exec chmod 644 {} +
chmod 755 "$OPT/src.new/bin/"strong-* "$OPT/src.new/install/strong-install.sh"
rm -rf "$OPT/src.old"
[ -d "$SRC" ] && mv "$SRC" "$OPT/src.old"
mv "$OPT/src.new" "$SRC"
rm -rf "$OPT/src.old"
ok "код в $SRC (только root может менять)"
F="$SRC/install/files"

# ---------------------------------------------------------------- 3. пользователи и папки
say "3/9 Пользователи и папки"
mkdir -p "$VAR/home"
chmod 755 "$VAR" "$VAR/home"
for u in "${ALL_USERS[@]}"; do
  case "$u" in
    strong-core)   h="$VAR/core" ;;
    strong-hermes) h="$VAR/home/hermes" ;;
    strong-proxy)  h=/nonexistent ;;
    *)             h="$VAR/home/${u#strong-}" ;;
  esac
  if ! id "$u" >/dev/null 2>&1; then
    useradd --system --user-group --shell /usr/sbin/nologin --home-dir "$h" --no-create-home "$u"
  fi
  for g in sudo admin adm docker lxd wheel; do
    if id -nG "$u" | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d "$u" "$g" >/dev/null; fi
  done
  usermod -L "$u" 2>/dev/null || true
  if [ "$h" != /nonexistent ]; then
    mkdir -p "$h"; chown "$u:$u" "$h"; chmod 700 "$h"
  fi
done
ok "пользователи: ${ALL_USERS[*]} (без входа и sudo)"

mkdir -p "$VAR/jobs" "$VAR/out" "$VAR/selftest" "$LOGD" "$ETC/secrets"
chown root:root "$VAR/jobs" "$VAR/out" "$VAR/selftest" "$LOGD" "$ETC"
chmod 755 "$VAR/jobs" "$VAR/out" "$VAR/selftest" "$LOGD" "$ETC"
chown root:root "$ETC/secrets"; chmod 700 "$ETC/secrets"
for i in "${!SLOTS[@]}"; do
  s=${SLOTS[$i]}; u=${ROLE_USERS[$i]}
  # Задание: пишет ядро, роль только читает. Ответ: пишет роль, ядро только читает.
  mkdir -p "$VAR/jobs/$s" "$VAR/out/$s"
  chown "strong-core:$u" "$VAR/jobs/$s"; chmod 2750 "$VAR/jobs/$s"
  chown "$u:strong-core" "$VAR/out/$s";  chmod 2750 "$VAR/out/$s"
  log="$LOGD/actions-$s.log"
  [ -e "$log" ] || install -m 640 -o "$u" -g strong-core /dev/null "$log"
  chattr +a "$log" 2>/dev/null || fail "не удалось сделать журнал $log только для дописывания"
done
chmod 700 /home/strong-build 2>/dev/null || true
for f in /etc/cron.deny /etc/at.deny; do
  touch "$f"; chmod 644 "$f"
  for u in "${ALL_USERS[@]}"; do grep -qx "$u" "$f" || echo "$u" >> "$f"; done
done
ok "папки: роли 700, задания 2750 (ядро→роль), ответы 2750 (роль→ядро), журналы действий +a"

# ---------------------------------------------------------------- 4. программы
say "4/9 Закреплённые программы"
mkdir -p "$OPT/bin"; chmod 755 "$OPT/bin"
fetch_check() {   # url sha256 dest
  retry curl -fsSL --proto '=https' --tlsv1.2 -o "$3.part" "$1"
  echo "$2  $3.part" | sha256sum -c --quiet - || { rm -f "$3.part"; fail "sha256 не совпал: $1"; }
  mv "$3.part" "$3"
}
if ! echo "$CLAUDE_SHA256  $OPT/bin/claude" | sha256sum -c --quiet - 2>/dev/null; then
  fetch_check "$CLAUDE_URL" "$CLAUDE_SHA256" "$WORK/claude"
  install -o root -g root -m 755 "$WORK/claude" "$OPT/bin/claude"
fi
ok "Claude Code $CLAUDE_VER (sha256 сверен)"
if [ ! -x "$OPT/bin/codex" ] || [ "$(cat "$OPT/bin/.codex-version" 2>/dev/null)" != "$CODEX_VER" ]; then
  fetch_check "$CODEX_URL" "$CODEX_SHA256" "$WORK/codex.tar.gz"
  mkdir "$WORK/codex"; tar -xzf "$WORK/codex.tar.gz" -C "$WORK/codex" --no-same-owner
  install -o root -g root -m 755 "$WORK/codex/codex-x86_64-unknown-linux-musl" "$OPT/bin/codex"
  echo "$CODEX_VER" > "$OPT/bin/.codex-version"
fi
ok "Codex $CODEX_VER (sha256 архива сверен)"

make_venv() {   # путь lock
  local v=$1 lock=$2
  [ -x "$v/bin/python" ] || python3 -m venv "$v"
  retry "$v/bin/pip" install -q --disable-pip-version-check --no-input --require-hashes --no-deps -r "$lock"
  chown -R root:root "$v"; chmod -R go-w "$v"
}
make_venv "$OPT/venv" "$SRC/core/requirements.lock";          ok "окружение ядра"
make_venv "$OPT/hermes-venv" "$SRC/hermes/requirements.lock"; ok "окружение Hermes 0.19.0"
make_venv "$OPT/voice-venv" "$SRC/voice/requirements.lock";   ok "окружение голоса (faster-whisper)"
make_venv "$OPT/office-venv" "$SRC/office/requirements.lock"; ok "окружение файлов Excel, Word, PDF (вид задачи «работа»)"

M="$OPT/models/whisper"
mkdir -p "$M"; chmod 755 "$OPT/models" "$M"
for line in "${WHISPER_FILES[@]}"; do
  set -- $line
  if ! echo "$2  $M/$1" | sha256sum -c --quiet - 2>/dev/null; then
    fetch_check "https://huggingface.co/$WHISPER_REPO/resolve/$WHISPER_REV/$1" "$2" "$WORK/$1"
    install -o root -g root -m 644 "$WORK/$1" "$M/$1"
  fi
done
ok "модель whisper small (int8), sha256 сверен"

# ---------------------------------------------------------------- 5. системные файлы
say "5/9 Системные файлы"
install -d -o root -g root -m 755 "$OPT/etc/claude-exec" "$OPT/etc/claude-arch"
install -o root -g root -m 644 "$F/claude-exec/managed-settings.json" "$OPT/etc/claude-exec/managed-settings.json"
install -o root -g root -m 644 "$F/claude-arch/managed-settings.json" "$OPT/etc/claude-arch/managed-settings.json"
install -o root -g root -m 644 "$F/strong.nft" "$ETC/strong.nft"
install -o root -g root -m 644 "$F/proxy.json" "$ETC/proxy.json"
[ -f "$ETC/core.env" ] || install -o root -g root -m 600 "$F/core.env.default" "$ETC/core.env"
printf 'STRONG_REPO=%s\nSTRONG_SRC_DIR=%s\nSTRONG_BIN_DIR=%s/bin\n' "$REPO_NAME" "$SRC" "$OPT" > "$WORK/roles.env"
install -o root -g root -m 644 "$WORK/roles.env" "$ETC/roles.env"
for u in "$F"/systemd/*.service; do install -o root -g root -m 644 "$u" /etc/systemd/system/; done
install -d -o root -g root -m 755 /etc/polkit-1/rules.d
install -o root -g root -m 644 "$F/50-strong.rules" /etc/polkit-1/rules.d/50-strong.rules
install -o root -g root -m 644 "$F/bwrap-strong.apparmor" /etc/apparmor.d/bwrap-strong
if command -v apparmor_parser >/dev/null && [ -d /sys/kernel/security/apparmor ]; then
  apparmor_parser -r /etc/apparmor.d/bwrap-strong
fi
# Внутренние ключи ядра ↔ Hermes (случайные, не владельца). Создаются один раз.
for k in core_api_key hermes_api_key; do
  if [ ! -s "$ETC/secrets/$k" ]; then
    (umask 077; python3 -I -c 'import secrets; print(secrets.token_hex(32))' > "$ETC/secrets/$k")
  fi
  chmod 600 "$ETC/secrets/$k"
done
# Ключ Claude ролей вводит владелец (strong-secrets models). До этого — заглушка: юниты ролей
# читают файл на вход (StandardInput=file:…), без файла они не запускаются.
[ -e "$ETC/secrets/claude_oauth_token" ] || (umask 077; echo "STRONG-PLACEHOLDER" > "$ETC/secrets/claude_oauth_token")
chmod 600 "$ETC/secrets/claude_oauth_token"
# PR (2): ключи хранилищ вводит владелец (strong-secrets repos). До этого — заглушки: ядро читает их как «ключа нет»,
# а юнит ядра без файла не запустится (LoadCredential).
for k in github_token_private github_token_crm_ro; do
  [ -e "$ETC/secrets/$k" ] || (umask 077; echo "STRONG-PLACEHOLDER" > "$ETC/secrets/$k")
  chmod 600 "$ETC/secrets/$k"
done
# Настройки Hermes: без терминала, файлов и браузера; узкие инструменты Стронга (MCP).
HH="$VAR/home/hermes/.hermes"
install -d -o strong-hermes -g strong-hermes -m 700 "$HH"
# Ключи подставляет Python из файлов: в командные строки они не попадают.
(umask 077; python3 -I - "$SRC/hermes/config.yaml.tmpl" "$WORK" "$OPT" "$SRC" "$ETC/secrets" <<'PY'
import sys
tmpl, work, opt, src, sec = sys.argv[1:6]
core_key = open(f"{sec}/core_api_key").read().strip()
hermes_key = open(f"{sec}/hermes_api_key").read().strip()
text = open(tmpl).read().replace("{{MCP_PYTHON}}", f"{opt}/hermes-venv/bin/python") \
    .replace("{{MCP_SCRIPT}}", f"{src}/core/mcp_strong.py").replace("{{CORE_KEY}}", core_key)
open(f"{work}/config.yaml", "w").write(text)
open(f"{work}/hermes.env", "w").write(
    f"API_SERVER_ENABLED=true\nAPI_SERVER_KEY={hermes_key}\nAPI_SERVER_HOST=127.0.0.1\nAPI_SERVER_PORT=8642\n")
PY
)
if [ -f "$HH/config.yaml" ]; then
  # модель и провайдер, записанные входом в ChatGPT, сохраняются
  "$OPT/hermes-venv/bin/python" -I - "$HH/config.yaml" "$WORK/config.yaml" <<'PY'
import sys, yaml
old = yaml.safe_load(open(sys.argv[1])) or {}
new = yaml.safe_load(open(sys.argv[2])) or {}
for k in ("model", "provider", "providers"):
    if k in old:
        new[k] = old[k]
yaml.safe_dump(new, open(sys.argv[2], "w"), allow_unicode=True, sort_keys=False)
PY
fi
install -o strong-hermes -g strong-hermes -m 600 "$WORK/config.yaml" "$HH/config.yaml"
install -o strong-hermes -g strong-hermes -m 600 "$WORK/hermes.env" "$HH/.env"
install -o strong-hermes -g strong-hermes -m 600 "$SRC/hermes/SOUL.md" "$HH/SOUL.md"
for p in strong-secrets strong-selftest strong-kill; do ln -sfn "$SRC/bin/$p" "/usr/local/sbin/$p"; done
systemctl daemon-reload
ok "юниты, polkit, AppArmor, управляемые настройки Claude Code, Hermes"

# ---------------------------------------------------------------- 6. подкачка
say "6/9 Память"
if [ "$(swapon --noheadings --show=NAME | wc -l)" = 0 ]; then
  if [ ! -f "$SWAP_FILE" ]; then
    fallocate -l "${SWAP_MB}M" "$SWAP_FILE" || dd if=/dev/zero of="$SWAP_FILE" bs=1M count="$SWAP_MB" status=none
    chmod 600 "$SWAP_FILE"
    mkswap -q "$SWAP_FILE" >/dev/null
  fi
  swapon "$SWAP_FILE"
  grep -q "^$SWAP_FILE " /etc/fstab || echo "$SWAP_FILE none swap sw 0 0" >> /etc/fstab
  ok "подкачка $SWAP_FILE включена ($SWAP_MB МБ)"
else
  ok "подкачка уже есть: $(swapon --noheadings --show=NAME | tr '\n' ' ')"
fi
echo 'vm.swappiness = 10' > /etc/sysctl.d/60-strong.conf
sysctl -q -p /etc/sysctl.d/60-strong.conf

# ---------------------------------------------------------------- 7. сеть
say "7/9 Сеть: правила nftables и прокси"
nft -c -f "$ETC/strong.nft"
systemctl enable -q strong-nft.service strong-proxy.service
systemctl restart strong-nft.service strong-proxy.service
sleep 2
systemctl is-active -q strong-nft.service || fail "strong-nft не запустился"
systemctl is-active -q strong-proxy.service || fail "strong-proxy не запустился"
ok "роли выходят в сеть только через свой порт прокси"
# Ядро, Hermes и роли запускает strong-secrets (после ввода ключей). При повторной установке —
# перезапуск уже работающих служб на новый код, режим «СТОП/работа» хранится в базе ядра.
for s in strong-core strong-hermes; do
  if systemctl is-enabled -q "$s.service" 2>/dev/null; then systemctl restart "$s.service"; fi
done

# ---------------------------------------------------------------- 8. проверка без секретов
say "8/9 Проверка без настоящих секретов (strong-selftest base)"
"$SRC/bin/strong-selftest" base || true

say "9/9 Готово"
echo "Коммит: $SHA"
echo "Итог проверки: /var/lib/strong/selftest/base.txt"
