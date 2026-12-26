#!/bin/bash
# Mac: double-click this file. (Linux: run ./start.command)
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "初回の準備をしています。数分かかります..."
  python3 -m venv .venv || { echo "Python 3 が見つかりません。README を見てください。"; read -r; exit 1; }
fi
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt
.venv/bin/python app/server.py
