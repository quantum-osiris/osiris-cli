set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
mkdir -p artifacts/provenance
cp /sdcard/Download/source_provenance.py osiris_cli/source_provenance.py
python3 -m osiris_cli.source_provenance --root . --node node-alpha --out artifacts/provenance/alpha.json --bundle artifacts/provenance/alpha-recovery.tgz > /dev/null
ls -l artifacts/provenance/
