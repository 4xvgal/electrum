#!/usr/bin/env bash
export HOME=~
set -eu

LND_DIR=${LND_DIR:-/tmp/lnd-mint}
LND_IMAGE=${LND_IMAGE:-lightninglabs/lnd:v0.21.8-beta}
LND_CONTAINER=${LND_CONTAINER:-electrum-regtest-lnd}
mkdir -p "$LND_DIR"

cat > "$LND_DIR/lnd.conf" <<EOF
[Application Options]
listen=127.0.0.1:9736
rpclisten=127.0.0.1:10009
restlisten=127.0.0.1:8081

[Bitcoin]
bitcoin.active=1
bitcoin.regtest=1
bitcoin.node=bitcoind

[Bitcoind]
bitcoind.rpchost=127.0.0.1:18554
bitcoind.rpcuser=doggman
bitcoind.rpcpass=donkey
bitcoind.rpcpolling=1
EOF

exec docker run --rm --network host --name "$LND_CONTAINER" \
    -v "$LND_DIR:/root/.lnd" \
    "$LND_IMAGE" --noseedbackup "$@"
