set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
cp /sdcard/Download/alpha_pubkey.py artifacts/provenance/alpha_pubkey.py
python3 artifacts/provenance/alpha_pubkey.py
cp artifacts/capabilities/alpha-signed.json /sdcard/Download/alpha-signed.json
ls -l /sdcard/Download/alpha-signed.json /sdcard/Download/alpha-capability-public.pub
