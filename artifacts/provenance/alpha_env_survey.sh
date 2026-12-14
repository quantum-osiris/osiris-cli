set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
uname -m
python3 --version
python3 -m pip --version 2>&1 || true
python3 /sdcard/Download/alpha_env_survey.py
python3 -m pip list 2>/dev/null | head -40 || true
df -h "$HOME" | tail -1
