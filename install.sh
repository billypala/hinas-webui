#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 root 运行：sudo bash install.sh" >&2
  exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${HINAS_WEBUI_DIR:-/opt/hinas-webui}"
UNIT="/etc/systemd/system/hinas-webui.service"

command -v python3 >/dev/null 2>&1 || { echo "缺少 python3" >&2; exit 1; }
command -v systemctl >/dev/null 2>&1 || { echo "缺少 systemd/systemctl" >&2; exit 1; }

install -d -m 755 "$DEST" "$DEST/backup"
install -m 755 "$SRC/server.py" "$DEST/server.py"
install -m 644 "$SRC/index.html" "$DEST/index.html"
install -m 644 "$SRC/player.py" "$DEST/player.py"
install -m 644 "$SRC/hinas-webui.service" "$UNIT"

systemctl daemon-reload
systemctl enable --now hinas-webui.service
systemctl --no-pager --full status hinas-webui.service | sed -n '1,12p'

echo
echo "安装完成：http://$(hostname -I 2>/dev/null | awk '{print $1}'):8080/"
echo "默认账号 root，默认密码沿用系统 root 密码（镜像默认 ecoo1234，请及时修改）。"