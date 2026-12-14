set -e
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export PYTHONPATH=$HOME/src/osiris-cli
cd $HOME/src/osiris-cli
mkdir -p $HOME/.osiris/bin artifacts/memory
python3 /sdcard/Download/alpha_memory_audit.py

mkdir -p $HOME/.osiris/bin
for f in alpha_lease_probe.py alpha_pubkey.py alpha_prov.sh alpha_pubkey.sh alpha_qualify.sh alpha_sign.sh alpha_resign.sh; do
  if [ -f "/sdcard/Download/$f" ]; then
    cp "/sdcard/Download/$f" "$HOME/.osiris/bin/$f"
    chmod 500 "$HOME/.osiris/bin/$f"
  fi
done
cd $HOME/.osiris/bin
sha256sum alpha_lease_probe.py alpha_pubkey.py alpha_prov.sh alpha_pubkey.sh alpha_qualify.sh alpha_sign.sh alpha_resign.sh > scripts.sha256
sha256sum -c scripts.sha256
ls -l $HOME/.osiris/bin
