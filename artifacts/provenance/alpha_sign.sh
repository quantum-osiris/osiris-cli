set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
mkdir -p artifacts/capabilities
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
  --models-file /sdcard/Download/alpha-models.json \
  --sequence 1 --ttl-s 300 \
  --out artifacts/capabilities/alpha-signed.json
python3 - <<'PY'
import pathlib
from osiris_cli.edge_ipc_client import get_private_key
key_dir = pathlib.Path("/data/data/com.termux/files/home/.osiris/capability-key")
key = get_private_key(key_dir)
pathlib.Path("/sdcard/Download/alpha-capability-public.pub").write_bytes(key.public_key().public_bytes_raw())
print("public_sha256", __import__("hashlib").sha256(key.public_key().public_bytes_raw()).hexdigest())
PY
cp artifacts/capabilities/alpha-signed.json /sdcard/Download/alpha-signed.json
ls -l /sdcard/Download/alpha-signed.json /sdcard/Download/alpha-capability-public.pub
