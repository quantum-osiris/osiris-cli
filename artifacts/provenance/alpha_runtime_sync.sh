set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
tar -xzf /sdcard/Download/alpha-runtime-sync.tgz
python3 -m py_compile osiris_cli/task_graph.py osiris_cli/engineering_cli.py osiris_cli/orchestration/task_protocol.py osiris_cli/orchestration/role_qualification.py osiris_cli/orchestration/model_router.py
python3 -m osiris_cli.source_provenance --root . --node node-alpha --out artifacts/provenance/alpha.json > /dev/null
cp artifacts/provenance/alpha.json /sdcard/Download/alpha-provenance-final.json
ls -l /sdcard/Download/alpha-provenance-final.json
