set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
cp /sdcard/Download/capability_registry.py osiris_cli/capability_registry.py
python3 -m py_compile osiris_cli/capability_registry.py
python3 -m osiris_cli.source_provenance --root . --node node-alpha \
  --out artifacts/provenance/alpha.json > /dev/null
DIGEST=$(python3 -c "import json; print(json.load(open('artifacts/provenance/alpha.json'))['runtime_source']['manifest_sha256'])")
echo "source_digest=$DIGEST"
python3 -m osiris_cli.capability_registry \
  --node node-alpha --substrate termux \
  --source-revision 5a5a077fcb3127b986e21ec62ab6009dcaa28e4d \
  --source-digest "$DIGEST" \
  --identity-file /sdcard/Download/alpha-identity.json \
  --models-file /sdcard/Download/alpha-models-qualified.json \
  --sequence 5 --ttl-s 300 \
  --out artifacts/capabilities/alpha-signed.json
cp artifacts/capabilities/alpha-signed.json /sdcard/Download/alpha-signed-5.json
ls -l /sdcard/Download/alpha-signed-5.json
