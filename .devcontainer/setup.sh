#!/usr/bin/env bash
# Установка внутри Codespace. Секретов не трогает, в сеть отправляет только запросы к PyPI.
# Все пакеты — точные версии с проверкой хешей (--require-hashes).
set -euo pipefail
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "STRONG 1/4: ядро → /opt/strong/venv"
sudo mkdir -p /opt/strong/share
sudo chown "$(id -u):$(id -g)" /opt/strong
python3 -m venv /opt/strong/venv
/opt/strong/venv/bin/python -I -c "
import sqlite3, sys
v = sqlite3.sqlite_version_info
sys.exit(0 if v >= (3, 42, 0) else f'SQLite {sqlite3.sqlite_version} < 3.42: DBOS не сможет записывать время. Нужен образ Debian 13 (trixie).')"
/opt/strong/venv/bin/pip install -q --require-hashes --no-deps -r "$REPO_DIR/core/requirements.lock"

echo "STRONG 2/4: общие файлы для Hermes (только чтение)"
sudo install -m 0644 "$REPO_DIR/core/mcp_strong.py" /opt/strong/share/mcp_strong.py
sudo install -m 0644 "$REPO_DIR/hermes/requirements.lock" /opt/strong/share/hermes-requirements.lock
sudo chown -R root:root /opt/strong/share

echo "STRONG 3/4: отдельный пользователь hermes без доступа к секретам и ключам ядра"
id hermes >/dev/null 2>&1 || sudo useradd -m -s /bin/bash hermes
sudo chmod 700 /home/hermes
# У vscode sudo без пароля только для root, а скрипты запускают Hermes через sudo -u hermes.
printf '%s ALL=(hermes) NOPASSWD: ALL\n' "$(id -un)" > /tmp/strong-hermes
sudo visudo -cf /tmp/strong-hermes
sudo install -o root -g root -m 0440 /tmp/strong-hermes /etc/sudoers.d/strong-hermes
rm -f /tmp/strong-hermes
sudo -n -u hermes true
sudo -u hermes -H python3 -m venv /home/hermes/venv
sudo -u hermes -H /home/hermes/venv/bin/pip install -q --require-hashes --no-deps \
  -r /opt/strong/share/hermes-requirements.lock

echo "STRONG 4/4: команды strong-login, strong-start, strong-stop"
for f in strong-login strong-start strong-stop; do
  chmod +x "$REPO_DIR/bin/$f"
  sudo ln -sf "$REPO_DIR/bin/$f" "/usr/local/bin/$f"
done
mkdir -p "$HOME/.strong-local" && chmod 700 "$HOME/.strong-local"
echo "Готово. В терминале наберите: strong-login"
