set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
SITE=$(python3 -c 'import site; print(site.getusersitepackages())')
echo "user_site=$SITE"
mkdir -p "$SITE"
tar -xzf /sdcard/Download/alpha-pytest-stack.tgz -C "$SITE"
python3 -m pytest --version
