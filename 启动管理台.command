#!/bin/zsh
# 双击即启：进入项目目录 → 准备数据 → 起管理台服务
cd "$(dirname "$0")"
echo "▶ 准备数据（爆款样本 + 营销文案）…"
python3 -m pip install --quiet openpyxl 2>/dev/null
python3 -m pipeline.webui_data || { echo "❌ 数据准备失败"; read; exit 1; }
echo "▶ 启动管理台…浏览器打开 http://localhost:8765 （关闭请按 Ctrl-C）"
sleep 1
open http://localhost:8765
python3 -m pipeline.webui
