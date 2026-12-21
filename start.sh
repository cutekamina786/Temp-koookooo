#!/usr/bin/env bash
set -e

if [ ! -f .env ]; then
    echo "❌ .env not found. Copy .env.example to .env and fill values."
    exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "❌ ffmpeg not found. Install it first."
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "❌ python3 not found."
    exit 1
fi

if [ ! -d .venv ]; then
    echo "🔧 Creating virtualenv..."
    python3 -m venv .venv
fi

source .venv/bin/activate

echo "📦 Installing dependencies..."
pip install --upgrade pip
# pyrofork and kurigram both install as the `pyrogram` module and will
# conflict if an old venv still has pyrofork from a previous run — remove
# it first so the kurigram pin in requirements.txt installs cleanly.
pip uninstall -y pyrofork >/dev/null 2>&1 || true
pip install -r requirements.txt

mkdir -p downloads temp

echo "🚀 Starting bot..."
exec python -u bot.py
