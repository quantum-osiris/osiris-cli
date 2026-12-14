set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
export OSIRIS_HOME=$HOME/.osiris
cd $HOME/src/osiris-cli
echo "== osiris engineering plan =="
python3 -c "from osiris_cli import osiris_repl; osiris_repl.main(['engineering','plan','Fix the signed-envelope node identity mismatch in task_protocol.open_message and verify it'])" 2>&1 | head -20
echo "== osiris nodes list =="
python3 -m osiris_cli.models_cli nodes list 2>&1 | head -10
echo "== osiris models routes (expired ad check) =="
python3 -m osiris_cli.models_cli models routes --node node-alpha 2>&1 | head -10
