set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
tar -xzf /sdcard/Download/alpha-governance-sync.tgz
python3 -m py_compile osiris_cli/task_graph.py osiris_cli/ide_api.py osiris_cli/orchestration/live_slice.py
cp /sdcard/Download/alpha_lease_probe.py artifacts/provenance/alpha_lease_probe.py
python3 artifacts/provenance/alpha_lease_probe.py > artifacts/provenance/alpha-lease-probe.json
cat artifacts/provenance/alpha-lease-probe.json
