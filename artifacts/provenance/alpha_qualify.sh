set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
mkdir -p artifacts/qualification
cp /sdcard/Download/role_qualification.py osiris_cli/orchestration/role_qualification.py
python3 -m py_compile osiris_cli/orchestration/role_qualification.py
python3 -m osiris_cli.orchestration.role_qualification --model llama3.2:3b --node node-alpha \
  --digest a80c4f17acd55265feec403c7aef86be0c25983ab279d83f3bcd3abbcb5b8b72 \
  --timeout 300 --out artifacts/qualification/alpha-llama3.2-3b.json > /sdcard/Download/alpha-qual.log 2>&1 || true
cat /sdcard/Download/alpha-qual.log
cp artifacts/qualification/alpha-llama3.2-3b.json /sdcard/Download/alpha-llama3.2-3b.json 2>/dev/null || true
