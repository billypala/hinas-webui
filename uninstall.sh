#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 root 运行：sudo bash uninstall.sh" >&2
  exit 1
fi

DEST="${HINAS_WEBUI_DIR:-/opt/hinas-webui}"
UNIT="/etc/systemd/system/hinas-webui.service"

systemctl disable --now hinas-webui.service 2>/dev/null || true
rm -f "$UNIT"
systemctl daemon-reload

if [ "${1:-}" = "--purge" ]; then
  rm -rf "$DEST"
  echo "已卸载并删除 $DEST"
else
  echo "已停止并移除服务；程序目录保留在 $DEST（使用 --purge 可一并删除）。"
fi