import hashlib
import pathlib

from osiris_cli.edge_ipc_client import get_private_key

key = get_private_key(pathlib.Path("/data/data/com.termux/files/home/.osiris/capability-key"))
raw = key.public_key().public_bytes_raw()
pathlib.Path("/sdcard/Download/alpha-capability-public.pub").write_bytes(raw)
print("public_sha256=" + hashlib.sha256(raw).hexdigest())
