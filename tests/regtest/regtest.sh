#!/usr/bin/env bash
export HOME=~
set -eu

TEST_SRK_CHANNELS=False

# alice -> bob -> carol

alice="./run_electrum --regtest -D /tmp/alice"
bob="./run_electrum --regtest -D /tmp/bob"
carol="./run_electrum --regtest -D /tmp/carol"

bitcoin_cli="bitcoin-cli -rpcuser=doggman -rpcpassword=donkey -rpcport=18554 -regtest"

function new_blocks()
{
    printf "mining $1 blocks\n"
    $bitcoin_cli generatetoaddress $1 $($bitcoin_cli getnewaddress) > /dev/null
}

function wait_until_htlcs_settled()
{
    msg="wait until $1's local_unsettled_sent is zero"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    while unsettled=$($cmd list_channels | jq '.[] | .local_unsettled_sent') && [ $unsettled != "0" ]; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi

        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}


function wait_for_balance()
{
    msg="wait until $1's balance reaches $2"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    while balance=$($cmd getbalance | jq '[.confirmed, .unconfirmed] | to_entries | map(select(.value != null).value) | map(tonumber) | add ') && (( $(echo "$balance < $2" | bc -l) )); do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi

        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_channel_open()
{
    msg="wait until $1 sees channel open"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    while channel_state=$($cmd list_channels | jq '.[0] | .state' | tr -d '"') && [ $channel_state != "OPEN" ]; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi

        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_channel_state()
{
    msg="wait until $1 sees channel in state $2"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    while [[ $($cmd list_channels | jq '.[0].state' | tr -d '"') != "$2" ]]; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi

        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_preimage()
{
    msg="wait until $1 has preimage for $2"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    while [[ $($cmd get_invoice $2 | jq '.preimage' | tr -d '"') == "null" ]]; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi

        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_spent()
{
    msg="wait until $1:$2 is spent"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    while true; do
        utxo=$($bitcoin_cli gettxout $1 $2)
        if [[ -z "$utxo" ]]; then break; fi  # utxo is spent (or never existed!)
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi

        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_for_chain_tip()
{
    msg="waiting until $1 catches up to chain tip"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=120
    declare -i elapsed_sec=0

    printf "$msg"
    while (( $($cmd getinfo | jq '.blockchain_height') < $($bitcoin_cli getblockcount) )); do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        printf '.'
    done

    $cmd wait_for_sync > /dev/null
    printf "\n"
}

function assert_utxo_exists()
{
    utxo=$($bitcoin_cli gettxout $1 $2)
    if [[ -z "$utxo" ]]; then
        echo "utxo $1:$2 does not exist"
        exit 1
    fi
}


lnd_dir=/tmp/lnd-mint
lnd_container=electrum-regtest-lnd
lnd_image=${LND_IMAGE:-lightninglabs/lnd:v0.21.8-beta}

function lnd_available()
{
    command -v docker > /dev/null && docker image inspect $lnd_image > /dev/null 2>&1
}

function lnd_cli()
{
    docker exec $lnd_container lncli --network=regtest "$@"
}

function lnd_init()
{
    rm -rf $lnd_dir 2> /dev/null || true
    if [[ -e $lnd_dir ]]; then
        docker run --rm -v /tmp:/cleanup --entrypoint sh $lnd_image -c "rm -rf /cleanup/$(basename $lnd_dir)"
    fi
}

function lnd_start()
{
    if ! lnd_available; then
        echo "docker or image $lnd_image not available, cannot start the mint LND node"
        exit 1
    fi
    mkdir -p $lnd_dir
    docker rm -f $lnd_container > /dev/null 2>&1 || true
    LND_DIR=$lnd_dir LND_IMAGE=$lnd_image ./tests/regtest/run_lnd.sh > /tmp/lnd-mint.log 2>&1 &
    wait_until_lnd_ready
}

function lnd_stop()
{
    docker stop $lnd_container > /dev/null 2>&1 || true
    declare -i elapsed_sec=0
    while docker inspect $lnd_container > /dev/null 2>&1; do
        if ((elapsed_sec > 30)); then
            echo "container $lnd_container did not stop"
            exit 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
    done
}

function wait_until_lnd_ready()
{
    msg="wait until lnd is synced to chain"
    declare -i timeout_sec=60
    declare -i elapsed_sec=0

    while ! lnd_cli getinfo 2> /dev/null | jq -e '.synced_to_chain' > /dev/null 2>&1; do
        state=$(docker inspect --format '{{.State.Status}}' $lnd_container 2> /dev/null || true)
        if [[ $state == exited || $state == dead ]]; then
            echo "container $lnd_container stopped: $state"
            cat /tmp/lnd-mint.log
            exit 1
        fi
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            cat /tmp/lnd-mint.log
            exit 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_lnd_channel_active()
{
    msg="wait until lnd sees channel with $1 active"
    declare -i timeout_sec=60
    declare -i elapsed_sec=0

    while ! lnd_cli listchannels 2> /dev/null | jq -e --arg pk "$1" '.channels[] | select(.remote_pubkey == $pk and .active)' > /dev/null 2>&1; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_peer_connected()
{
    msg="wait until $1 sees peer $2"
    cmd="./run_electrum --regtest -D /tmp/$1"
    declare -i timeout_sec=30
    declare -i elapsed_sec=0

    while ! $cmd list_peers 2> /dev/null | jq -e --arg pk "$2" '.[] | select(.node_id == $pk and .initialized)' > /dev/null 2>&1; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            exit 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function wait_until_lnd_invoice_state()
{
    msg="wait until lnd invoice $1 is $2"
    declare -i timeout_sec=30
    declare -i elapsed_sec=0

    while [[ $(lnd_cli lookupinvoice $1 2> /dev/null | jq -r '.state') != "$2" ]]; do
        if ((elapsed_sec > timeout_sec)); then
            printf "Timeout of %i s exceeded\n" "$elapsed_sec"
            lnd_cli lookupinvoice $1 || true
            exit 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
        msg="$msg."
        printf "$msg\r"
    done
    printf "\n"
}

function swapserver_lnd_open_channel()
{
    wait_for_balance bob 1
    echo "lnd connects to swapserver"
    bob_node=$($bob nodeid)
    bob_pubkey=${bob_node%%@*}
    lnd_pubkey=$(lnd_cli getinfo | jq -r ".identity_pubkey")
    lnd_cli connect $bob_node
    wait_until_peer_connected bob $lnd_pubkey
    echo "swapserver opens channel to lnd"
    channel=$($bob open_channel $lnd_pubkey 0.05 --password='')
    echo "channel outpoint: $channel"
    new_blocks 3
    wait_until_channel_open bob
    wait_until_lnd_channel_active $bob_pubkey
}

function new_lnd_hold_invoice()
{
    read hold_preimage hold_hash < <(python3 -c 'import hashlib, os; p = os.urandom(32); print(p.hex(), hashlib.sha256(p).hexdigest())')
    hold_invoice=$(lnd_cli addholdinvoice $hold_hash --amt=100000 --cltv_expiry_delta=432 | jq -r ".payment_request")
}


poc_electrum=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
poc_root=$(cd "$poc_electrum/.." && pwd)
poc_user_dir=/tmp/poc-user
poc_user="./run_electrum --regtest -D $poc_user_dir"
poc_user_wallet=$poc_user_dir/regtest/wallets/default_wallet
poc_cli=$poc_root/cdk/target/debug/examples/bolt11-hold-mint
poc_swap_amount=400000

function poc_stack()
{
    "$poc_root/scripts/poc-stack.sh" "$@"
}

function poc_user_init()
{
    rm -rf $poc_user_dir
    $poc_user create --offline > /dev/null
    $poc_user setconfig --offline server 127.0.0.1:51001:t
    address=$($poc_user getunusedaddress -o -w $poc_user_wallet)
    echo "funding the fresh onchain-only user wallet: $address"
    $bitcoin_cli sendtoaddress $address 0.05
    new_blocks 1
}

function poc_user_balance_sat()
{
    $poc_user daemon -d > /dev/null
    $poc_user load_wallet > /dev/null
    $poc_user wait_for_sync > /dev/null
    $poc_user getbalance | jq -r '(((.confirmed // "0") | tonumber) + ((.unconfirmed // "0") | tonumber)) * 100000000 | round'
    $poc_user stop > /dev/null 2>&1 || true
}

function poc_mine_while_running()
{
    local pid=$1 timeout=${2:-300}
    declare -i elapsed_sec=0
    while kill -0 $pid 2> /dev/null; do
        if [[ -n $($bitcoin_cli getrawmempool | jq -r '.[0] // empty') ]]; then
            new_blocks 1
        fi
        if ((elapsed_sec > timeout)); then
            echo "the watched process did not finish in $elapsed_sec s"
            kill $pid 2> /dev/null || true
            return 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
    done
}

function poc_swap()
{
    echo "running the bolt11_hold swap for $poc_swap_amount sat"
    BOLT11_HOLD_CLI_DIR=$poc_user_dir/cli "$poc_electrum/env/bin/python" \
        contrib/bolt11_hold_swap/bolt11_hold_swap.py swap \
        --amount-sat $poc_swap_amount \
        --swapper http://localhost:5455 \
        --mint http://127.0.0.1:3338 \
        --cli $poc_cli \
        --electrum-path $poc_user_dir \
        --wallet $poc_user_wallet \
        --poll-interval 1 \
        --hold-timeout 180 \
        --claim-timeout 300 \
        "$@" \
        > $poc_user_dir/swap.json 2> $poc_user_dir/swap.log &
    swap_pid=$!
    poc_mine_while_running $swap_pid 300 || true
    if ! wait $swap_pid; then
        echo "the swap failed"
        cat $poc_user_dir/swap.json || true
        tail -n 20 $poc_user_dir/swap.log
        return 1
    fi
    cat $poc_user_dir/swap.json
}

function poc_watcher()
{
    echo "starting the watcher on the watch directory"
    BOLT11_HOLD_CLI_DIR=$poc_user_dir/cli "$poc_electrum/env/bin/python" \
        contrib/bolt11_hold_swap/bolt11_hold_watcher.py \
        --watch-dir $poc_user_dir/regtest/wallets/bolt11_hold_swaps \
        --cli $poc_cli \
        --electrum-path $poc_user_dir \
        --poll-interval 1 \
        > $poc_user_dir/watch.json 2> $poc_user_dir/watch.log &
    watch_pid=$!
    poc_mine_while_running $watch_pid 300 || true
    if ! wait $watch_pid; then
        echo "the watcher failed"
        cat $poc_user_dir/watch.json || true
        tail -n 20 $poc_user_dir/watch.log
        return 1
    fi
    cat $poc_user_dir/watch.json
}

function poc_lockup_spender()
{
    local funding_txid=$1 vout=$2 timeout=${3:-60}
    declare -i elapsed_sec=0
    local spender
    while true; do
        spender=$($bitcoin_cli gettxspendingprevout \
            "[{\"txid\":\"$funding_txid\",\"vout\":$vout}]" | jq -r '.[0].spendingtxid // empty')
        if [[ -n $spender ]]; then
            echo $spender
            return 0
        fi
        if ((elapsed_sec > timeout)); then
            echo "the lockup outpoint $funding_txid:$vout was not spent in $elapsed_sec s" >&2
            exit 1
        fi
        new_blocks 1 >&2
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
    done
}

function poc_quote_status()
{
    BOLT11_HOLD_CLI_DIR=$poc_user_dir/cli $poc_cli status "$1"
}

function poc_mint()
{
    BOLT11_HOLD_CLI_DIR=$poc_user_dir/cli $poc_cli mint "$1"
}

function poc_wait_for_quote_state()
{
    local quote=$1 expected=$2 timeout=${3:-90}
    declare -i elapsed_sec=0
    while true; do
        state=$(poc_quote_status $quote | jq -r '.hold_state // empty')
        if [[ $state == "$expected" ]]; then
            return 0
        fi
        if ((elapsed_sec > timeout)); then
            echo "mint quote $quote stayed $state, not $expected, for $elapsed_sec s"
            return 1
        fi
        sleep 1
        elapsed_sec=$((elapsed_sec + 1))
    done
}

if [[ ${2:-} == "lnd" ]]; then
    case $1 in
        init) lnd_init ;;
        start) lnd_start ;;
        stop) lnd_stop ;;
        *) echo "unsupported lnd action: $1"; exit 1 ;;
    esac
    exit 0
fi

if [[ $# -eq 0 ]]; then
    echo "syntax: init|start|open|status|pay|close|stop"
    exit 1
fi

if [[ $1 == "new_block" ]]; then
    new_blocks 1
fi

if [[ $1 == "init" ]]; then
    echo "initializing $2"
    rm -rf /tmp/$2/
    agent="./run_electrum --regtest -D /tmp/$2"
    $agent create --offline > /dev/null
    $agent setconfig --offline test_ln_open_srk_channels $TEST_SRK_CHANNELS
    $agent setconfig --offline log_to_file True
    $agent setconfig --offline use_gossip True
    $agent setconfig --offline server 127.0.0.1:51001:t
    $agent setconfig --offline lightning_to_self_delay 144
    $agent setconfig --offline test_force_disable_mpp True
    echo "funding $2"
    # note: changing the funding amount affects all tests, as they rely on "wait_for_balance"
    $bitcoin_cli sendtoaddress $($agent getunusedaddress -o -w "/tmp/$2/regtest/wallets/default_wallet") 1
fi

if [[ $1 == "setconfig" ]]; then
    # use this to set config vars that need to be set before the daemon is started
    agent="./run_electrum --regtest -D /tmp/$2"
    $agent setconfig --offline $3 $4
fi

# start daemons. Bob is started first because he is listening
if [[ $1 == "start" ]]; then
    agent="./run_electrum --regtest -D /tmp/$2"
    $agent daemon -d
    $agent load_wallet
    $agent wait_for_sync
fi

if [[ $1 == "stop" ]]; then
    agent="./run_electrum --regtest -D /tmp/$2"
    $agent stop || true
fi


# alice sends two payments, then broadcast ctx after first payment.
# thus, bob needs to redeem both to_local and to_remote


if [[ $1 == "breach" ]]; then
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    request=$($bob add_request 0.01 --lightning | jq -r ".lightning_invoice")
    echo "alice pays"
    $alice lnpay $request
    sleep 2
    ctx=$($alice get_channel_ctx $channel --iknowwhatimdoing)
    request=$($bob add_request 0.01 --lightning | jq -r ".lightning_invoice")
    echo "alice pays again"
    $alice lnpay $request
    echo "alice broadcasts old ctx"
    $bitcoin_cli sendrawtransaction $ctx
    new_blocks 1
    wait_until_channel_state bob CLOSED
    new_blocks 1
    wait_for_balance bob 1.14
    $bob getbalance
fi


if [[ $1 == "collaborative_close" ]]; then
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    echo "alice closes channel"
    request=$($bob close_channel $channel)
fi


if [[ $1 == "swapserver_success_reverse" ]]; then
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    echo "alice initiates reverse-swap"
    dryrun=$($alice reverse_swap 0.02 dryrun)
    onchain_amount=$(echo $dryrun| jq -r ".onchain_amount")
    prepayment=$(echo $dryrun| jq -r ".prepayment")
    swap=$($alice reverse_swap 0.02 $onchain_amount --prepayment $prepayment)
    echo $swap | jq
    funding_txid=$(echo $swap| jq -r ".funding_txid")
    assert_utxo_exists $funding_txid 0
    new_blocks 1
    wait_until_spent $funding_txid 0
    wait_until_htlcs_settled alice
fi


if [[ $1 == "swapserver_success_forward" ]]; then
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='' --push_amount=0.075)
    new_blocks 3
    wait_until_channel_open alice
    echo "alice initiates forward-swap"
    dryrun=$($alice normal_swap 0.02 dryrun)
    lightning_amount=$(echo $dryrun| jq -r ".lightning_amount")
    swap=$($alice normal_swap 0.02 $lightning_amount)
    echo $swap | jq
    funding_txid=$(echo $swap| jq -r ".txid")
    assert_utxo_exists $funding_txid 0
    new_blocks 1
    wait_until_spent $funding_txid 0
    wait_until_htlcs_settled bob
fi


if [[ $1 == "swapserver_lnd_channel" ]]; then
    swapserver_lnd_open_channel
    lnd_cli listchannels | jq '.channels[] | {remote_pubkey, local_balance, remote_balance, active}'
fi


if [[ $1 == "swapserver_lnd_hold_invoice" ]]; then
    swapserver_lnd_open_channel
    new_lnd_hold_invoice
    echo "bob pays lnd hold invoice"
    $bob lnpay $hold_invoice > /tmp/bob/lnd_hold_lnpay.json 2> /tmp/bob/lnd_hold_lnpay.err &
    lnpay_pid=$!
    wait_until_lnd_invoice_state $hold_hash ACCEPTED
    inv=$(lnd_cli lookupinvoice $hold_hash)
    echo "$inv" | jq '{state, htlc_count: ([.htlcs[] | select(.state == "ACCEPTED")] | length), htlcs: [.htlcs[] | {expiry_height, amt_msat, state}]}'
    echo "$inv" | jq -e '[.htlcs[] | select(.state == "ACCEPTED")] | length >= 2' > /dev/null
    tip_height=$($bitcoin_cli getblockcount)
    for expiry_height in $(echo "$inv" | jq -r '.htlcs[] | select(.state == "ACCEPTED") | .expiry_height'); do
        if ((expiry_height < tip_height + 432)); then
            echo "htlc expiry_height $expiry_height is below $((tip_height + 432))"
            exit 1
        fi
    done
    echo "lnd settles hold invoice"
    lnd_cli settleinvoice $hold_preimage
    wait_until_lnd_invoice_state $hold_hash SETTLED
    lnd_cli lookupinvoice $hold_hash | jq '{state, settle_date, htlcs: [.htlcs[] | {expiry_height, amt_msat, state}]}'
    wait $lnpay_pid || true
    jq '{success, preimage}' /tmp/bob/lnd_hold_lnpay.json
    if ! jq -e --arg p "$hold_preimage" '.success and .preimage == $p' /tmp/bob/lnd_hold_lnpay.json > /dev/null; then
        echo "bob's payment did not succeed with preimage $hold_preimage"
        cat /tmp/bob/lnd_hold_lnpay.json
        exit 1
    fi
    echo "lnd cancels accepted hold invoice"
    new_lnd_hold_invoice
    $bob lnpay $hold_invoice --timeout 10 > /tmp/bob/lnd_hold_cancel.json 2> /tmp/bob/lnd_hold_cancel.err &
    lnpay_pid=$!
    wait_until_lnd_invoice_state $hold_hash ACCEPTED
    lnd_cli cancelinvoice $hold_hash
    wait_until_lnd_invoice_state $hold_hash CANCELED
    wait $lnpay_pid || true
    inv=$(lnd_cli lookupinvoice $hold_hash)
    echo "$inv" | jq '{state, htlcs: [.htlcs[] | {expiry_height, amt_msat, state}]}'
    echo "$inv" | jq -e '[.htlcs[] | select(.state != "CANCELED")] | length == 0' > /dev/null
    jq '{success, preimage}' /tmp/bob/lnd_hold_cancel.json
    if ! jq -e '.success == false' /tmp/bob/lnd_hold_cancel.json > /dev/null; then
        echo "bob's payment to the canceled invoice did not fail"
        cat /tmp/bob/lnd_hold_cancel.json
        exit 1
    fi
fi


if [[ $1 == "swapserver_forceclose" ]]; then
    # Alice starts reverse-swap with Bob.
    # Alice sends hold-HTLCs via LN, Bob funds locking script onchain.
    # Bob force-closes the channel, before swap-funding-tx gets mined.
    # After swap-funding-tx gets mined, Alice broadcasts onchain claim tx, revealing preimage.
    # Bob finds preimage onchain, and creates HTLC-success tx to spend own ctx htlc output onchain.
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    echo "alice initiates swap"
    dryrun=$($alice reverse_swap 0.02 dryrun)
    onchain_amount=$(echo $dryrun| jq -r ".onchain_amount")
    prepayment=$(echo $dryrun| jq -r ".prepayment")
    swap=$($alice reverse_swap 0.02 $onchain_amount --prepayment $prepayment)
    echo $swap | jq
    funding_txid=$(echo $swap| jq -r ".funding_txid")
    ctx_id=$($bob close_channel --force $channel)
    new_blocks 1
    wait_until_spent $funding_txid 0 # alice reveals preimage
    new_blocks 1
    if [ $TEST_SRK_CHANNELS != True ] ; then  # anchors
        output_index=3  # received_htlc_output in bob's ctx. FIXME index depends on Alice not using MPP
    else  # srk
        output_index=1
    fi
    # wait until Bob finds preimage onchain and uses it to create an htlc_success tx
    wait_until_spent $ctx_id $output_index
    new_blocks 144
    wait_for_balance bob 0.999
    # check that the closing tx is in alice's onchain_history. Since this tx does not
    # touch alice's wallet addresses, this test requires accounting_addresses to be set
    $alice stop
    if [[ ! $($alice -o onchain_history| jq --arg txid $ctx_id '.[]|select(.txid == $txid)') ]]; then
       echo "accounting_address not set"
       exit 1
    fi
fi


if [[ $1 == "swapserver_refund" ]]; then
    # Alice starts reverse-swap with Bob.
    # Alice sends hold-HTLCs via LN, Bob funds locking script onchain.
    # Alice never broadcasts onchain claim tx. Bob will use timeout path onchain.
    # Then Bob fails hold-HTLCs via LN.
    # Channel stays open.
    $alice setconfig test_swapserver_refund true
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    echo "alice initiates swap"
    dryrun=$($alice reverse_swap 0.02 dryrun)
    onchain_amount=$(echo $dryrun| jq -r ".onchain_amount")
    prepayment=$(echo $dryrun| jq -r ".prepayment")
    swap=$($alice reverse_swap 0.02 $onchain_amount --prepayment $prepayment)
    echo $swap | jq
    funding_txid=$(echo $swap| jq -r ".funding_txid")
    # mine past LOCKTIME_DELTA_REFUND (70), so that bob can refund
    new_blocks 75
    wait_until_spent $funding_txid 0
    # bob only fails the hold-HTLCs once his refund tx is final (SPENDER_FINALITY_DELAY)
    new_blocks 8
    wait_until_htlcs_settled alice
fi


if [[ $1 == "lnwatcher_waits_until_fees_go_down" ]]; then
    # Alice sends two HTLCs to Bob (one for small invoice, one for large invoice), which Bob will hold.
    # Alice requests Bob to force-close the channel, while the HTLCs are pending. Bob force-closes.
    # Fee levels rise, to the point where the small HTLC is not economical to claim.
    #                  Alice sweeps the large HTLC (via onchain timeout), but not the small one.
    # Then, fee levels go back down, and Alice sweeps the small HTLC.
    # This test checks Alice does not abandon channel outputs that are temporarily ~dust due to
    # mempool spikes, and keeps watching the channel in hope of fees going down.
    $alice setconfig test_force_disable_mpp true
    $alice setconfig test_force_mpp false
    wait_for_balance alice 1
    $alice setconfig test_disable_automatic_fee_eta_update true
    $alice test_inject_fee_etas "{2:1000}"
    $bob test_inject_fee_etas "{2:1000}"
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    chan_funding_txid=$(echo "$channel" | cut -d ":" -f 1)
    chan_funding_outidx=$(echo "$channel" | cut -d ":" -f 2)
    new_blocks 3
    wait_until_channel_open alice
    # Alice sends an HTLC to Bob, which Bob will hold indefinitely. Alice's lnpay will time out.
    invoice1=$($bob add_hold_invoice deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbee1 \
                    --amount 0.0004 --min_final_cltv_expiry_delta 300 | jq -r ".invoice")
    invoice2=$($bob add_hold_invoice deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbee2 \
                    --amount 0.04 --min_final_cltv_expiry_delta 300 | jq -r ".invoice")
    set +e
    $alice lnpay $invoice1 --timeout 3
    $alice lnpay $invoice2 --timeout 3
    set -e
    # After a while, Alice gets impatient and gets Bob to close the channel.
    new_blocks 20
    $alice request_force_close $channel
    wait_until_spent $chan_funding_txid $chan_funding_outidx
    $bob stop  # bob closes and then disappears. FIXME this is a hack to prevent Bob claiming the fake-hold-invoice-htlc onchain
    new_blocks 1
    wait_until_channel_state alice CLOSED
    ctx_id=$($alice list_channels | jq -r ".[0].closing_txid")
    if [ $TEST_SRK_CHANNELS != True ] ; then  # anchors
        htlc_output_index1=2
        htlc_output_index2=3
        to_alice_index=4  # Bob's to_remote
        wait_until_spent $ctx_id $to_alice_index
    else  # srk
        htlc_output_index1=0
        htlc_output_index2=1
        to_alice_index=2
    fi
    new_blocks 1
    assert_utxo_exists $ctx_id $htlc_output_index1
    assert_utxo_exists $ctx_id $htlc_output_index2
    # fee levels rise. now small htlc is ~dust
    $alice test_inject_fee_etas "{2:300000}"
    new_blocks 300  # this goes past the CLTV of the HTLC-output in ctx
    wait_until_spent $ctx_id $htlc_output_index2
    assert_utxo_exists $ctx_id $htlc_output_index1
    new_blocks 24  # note: >20 blocks depth is considered "DEEP" by lnwatcher
    sleep 1  # give time for Alice to make mistakes, such as abandoning the channel. which it should NOT do.
    new_blocks 1
    # Alice goes offline and comes back later, 1
    $alice stop
    $alice daemon -d
    $alice test_inject_fee_etas "{2:300000}"
    $alice load_wallet
    $alice wait_for_sync
    new_blocks 1
    sleep 1  # give time for Alice to make mistakes
    # Alice goes offline and comes back later, 2
    $alice stop
    $alice daemon -d
    $alice test_inject_fee_etas "{2:300000}"
    $alice load_wallet
    $alice wait_for_sync
    new_blocks 1
    sleep 1  # give time for Alice to make mistakes
    # fee levels go down. time to claim the small htlc
    $alice test_inject_fee_etas "{2:1000}"
    new_blocks 1
    wait_until_spent $ctx_id $htlc_output_index1
    new_blocks 1
    wait_for_balance alice 0.9995
fi


if [[ $1 == "extract_preimage" ]]; then
    # Alice sends htlc1 to Bob.  Bob sends htlc2 to Alice.
    # Neither one of them settles, they hold the htlcs, and Bob force-closes.
    # Bob's ctx contains two htlc outputs: "received" htlc1, and "offered" htlc2.
    # Bob also broadcasts an HTLC-success tx for received htlc1, revealing the preimage.
    # Alice broadcasts a direct-spend of the offered htlc2, revealing the preimage.
    # This test checks that
    # - Alice successfully extracts the preimage for htlc1 from Bob's HTLC-success tx, and
    # - Bob successfully extracts the preimage for htlc2 from Alice's direct spend tx
    # note: actually, due to MPP, there will be more htlcs in the ctx:
    #       we force alice to use MPP, but force bob NOT to use MPP
    $alice setconfig test_force_disable_mpp false
    $alice setconfig test_force_mpp true
    $bob setconfig test_force_disable_mpp true
    $bob setconfig test_force_mpp false
    $alice enable_htlc_settle false
    $bob enable_htlc_settle false
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    $alice open_channel $bob_node 0.15 --password='' --push_amount=0.075
    new_blocks 3
    wait_until_channel_open alice
    chan_id=$($alice list_channels | jq -r ".[0].channel_point")
    # alice pays bob
    request1=$($bob add_request 0.04 --lightning --memo "test1")
    invoice1=$(echo $request1 | jq -r ".lightning_invoice")
    rhash1=$(echo $request1 | jq -r ".rhash")
    screen -S alice_payment -dm -L -Logfile /tmp/alice/screen1.log $alice lnpay $invoice1 --timeout=600
    sleep 1
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo 'enable_htlc_settle did not work (bob settled)'
        exit 1
    fi
    # bob pays alice
    request2=$($alice add_request 0.04 --lightning --memo "test2")
    invoice2=$(echo $request2 | jq -r ".lightning_invoice")
    rhash2=$(echo $request2 | jq -r ".rhash")
    screen -S bob_payment -dm -L -Logfile /tmp/bob/screen2.log $bob lnpay $invoice2 --timeout=600
    sleep 1
    unsettled=$($bob list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo 'enable_htlc_settle did not work (alice settled)'
        exit 1
    fi
    # bob force closes
    $bob close_channel $chan_id --force
    new_blocks 1
    wait_until_preimage alice $rhash1
    wait_until_preimage bob $rhash2
    while screen -ls | grep -q _payment; do sleep 1; done  # wait until lnpay return before checking logs
    # check both "lnpay" commands succeeded
    success=$(cat /tmp/alice/screen1.log | jq -r ".success")
    if [[ "$success" != "true" ]]; then echo "alice payment failed"; exit 1; fi
    success=$(cat /tmp/bob/screen2.log | jq -r ".success")
    if [[ "$success" != "true" ]]; then echo "bob payment failed"; exit 1; fi
    cat /tmp/alice/screen1.log
    cat /tmp/bob/screen2.log
fi


if [[ $1 == "redeem_offered_htlcs" ]]; then
    # alice force closes and redeems using htlc timeout
    $bob enable_htlc_settle false
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    $alice open_channel $bob_node 0.15 --password=''
    new_blocks 3
    wait_until_channel_open alice
    # alice pays bob
    invoice=$($bob add_request 0.04 --lightning --memo "test" | jq -r ".lightning_invoice")
    $alice lnpay $invoice --timeout=1 || true
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo 'enable_htlc_settle did not work'
        exit 1
    fi
    # bob goes away
    $bob stop
    echo "alice balance before closing channel:" $($alice getbalance)
    balance_before=$($alice getbalance | jq '[.confirmed, .unconfirmed, .lightning] | to_entries | map(select(.value != null).value) | map(tonumber) | add ')
    # alice force closes the channel
    chan_id=$($alice list_channels | jq -r ".[0].channel_point")
    $alice close_channel $chan_id --force
    new_blocks 1
    sleep 3
    echo "alice balance after closing channel:" $($alice getbalance)
    new_blocks 150
    sleep 10
    new_blocks 1
    sleep 3
    echo "alice balance after CLTV" $($alice getbalance)
    new_blocks 150
    sleep 10
    new_blocks 1
    sleep 3
    echo "alice balance after CSV" $($alice getbalance)
    # fixme: add local to getbalance
    wait_for_balance alice $(echo "$balance_before - 0.02" | bc -l)
    $alice getbalance
fi


if [[ $1 == "redeem_received_htlcs" ]]; then
    # bob force closes and redeems with the preimage
    $bob enable_htlc_settle false
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    $alice open_channel $bob_node 0.15 --password=''
    new_blocks 3
    wait_until_channel_open alice
    # alice pays bob
    invoice=$($bob add_request 0.04 --lightning --memo "test" | jq -r ".lightning_invoice")
    $alice lnpay $invoice --timeout=1 || true
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo 'enable_htlc_settle did not work'
        exit 1
    fi
    $alice stop
    chan_id=$($bob list_channels | jq -r ".[0].channel_point")
    $bob close_channel $chan_id --force
    # if we exit here, bob GUI will show a warning
    new_blocks 1
    wait_for_balance bob 1.038
fi


if [[ $1 == "breach_with_unspent_htlc" ]]; then
    $bob enable_htlc_settle false
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    echo "alice pays bob"
    invoice=$($bob add_request 0.04 --lightning --memo "test" | jq -r ".lightning_invoice")
    $alice lnpay $invoice --timeout=1 || true
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo "enable_htlc_settle did not work, $unsettled"
        exit 1
    fi
    ctx=$($alice get_channel_ctx $channel --iknowwhatimdoing)
    $bob enable_htlc_settle true
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" != "0" ]]; then
        echo "enable_htlc_settle did not work, $unsettled"
        exit 1
    fi
    echo "alice breaches with old ctx"
    $bitcoin_cli sendrawtransaction $ctx
    new_blocks 1
    wait_for_balance bob 1.14
    # bob has now spent the htlc output with a justice tx. He must keep processing the
    # outputs of the ctx after seeing it, else the channel never gets marked as redeemed.
    new_blocks 25
    wait_until_channel_state bob REDEEMED
fi


if [[ $1 == "breach_with_spent_htlc" ]]; then
    $bob enable_htlc_settle false
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    new_blocks 3
    wait_until_channel_open alice
    echo "alice pays bob"
    invoice=$($bob add_request 0.04 --lightning --memo "test" | jq -r ".lightning_invoice")
    $alice lnpay $invoice --timeout=1 || true
    ctx=$($alice get_channel_ctx $channel --iknowwhatimdoing)
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo "enable_htlc_settle did not work, $unsettled"
        exit 1
    fi
    cp /tmp/alice/regtest/wallets/default_wallet /tmp/alice/regtest/wallets/toxic_wallet
    $bob enable_htlc_settle true
    wait_until_htlcs_settled alice
    echo $($bob getbalance)
    echo "bob goes offline"
    $bob stop
    ctx_id=$($bitcoin_cli sendrawtransaction $ctx)
    echo "alice breaches with old ctx:" $ctx_id
    new_blocks 1
    if [[ $($bitcoin_cli gettxout $ctx_id 0 | jq '.confirmations') != "1" ]]; then
        echo "breach tx not confirmed"
        exit 1
    fi
    echo "wait for cltv_expiry blocks"
    # note: this will let alice redeem both to_local and the htlc.
    # (to_local needs to_self_delay blocks; htlc needs whatever we put in invoice)
    new_blocks 150
    $alice stop
    $alice daemon -d
    $alice load_wallet -w /tmp/alice/regtest/wallets/toxic_wallet
    # wait until alice has spent both ctx outputs
    echo "alice spends to_local and htlc outputs"
    if [ $TEST_SRK_CHANNELS != True ] ; then  # anchors
        # to_local_anchor/to_remote_anchor: 0 and 1 (both are present due to untrimmed htlcs)
        # htlc: 2, to_local: 3
        wait_until_spent $ctx_id 2
        wait_until_spent $ctx_id 3
    else  # srk
        # htlc: 0, to_local: 1
        wait_until_spent $ctx_id 0
        wait_until_spent $ctx_id 1
    fi
    new_blocks 1
    echo "bob comes back"
    $bob daemon -d
    sleep 1
    $bob load_wallet
    wait_for_balance bob 1.039
    $bob getbalance
fi

if [[ $1 == "watchtower" ]]; then
    wait_for_balance alice 1
    echo "alice opens channel"
    bob_node=$($bob nodeid)
    channel=$($alice open_channel $bob_node 0.15 --password='')
    echo "channel outpoint: $channel"
    new_blocks 3
    wait_until_channel_open alice
    echo "alice pays bob"
    invoice1=$($bob add_request 0.01 --lightning --memo "invoice1" | jq -r ".lightning_invoice")
    $alice lnpay $invoice1
    ctx=$($alice get_channel_ctx $channel --iknowwhatimdoing)
    echo "alice pays bob again"
    invoice2=$($bob add_request 0.01 --lightning --memo "invoice2" | jq -r ".lightning_invoice")
    $alice lnpay $invoice2
    bob_ctn=$($bob list_channels | jq '.[0].local_ctn')
    msg="waiting until watchtower is synchronized"
    # watchtower needs to be at latest revoked ctn
    while watchtower_ctn=$($bob get_watchtower_ctn $channel) && [[ $watchtower_ctn != $((bob_ctn-1)) ]]; do
        sleep 0.1
        printf "$msg $bob_ctn $watchtower_ctn\r"
    done
    printf "\n"
    echo "stopping alice and bob"
    $bob stop
    $alice stop
    ctx_id=$($bitcoin_cli sendrawtransaction $ctx)
    echo "alice breaches with old ctx:" $ctx_id
    echo "watchtower publishes justice transaction"
    if [ $TEST_SRK_CHANNELS != True ] ; then  # anchors
        output_index=3
    else  # srk
        output_index=1
    fi
    wait_until_spent $ctx_id $output_index  # alice's to_local gets punished
fi

if [[ $1 == "fw_fail_htlc" ]]; then
    $carol enable_htlc_settle false
    bob_node=$($bob nodeid)
    wait_for_balance carol 1
    echo "alice and carol open channels with bob"
    chan_id1=$($alice open_channel $bob_node 0.15 --password='' --push_amount=0.075)
    chan_id2=$($carol open_channel $bob_node 0.15 --password='' --push_amount=0.075)
    new_blocks 3
    wait_until_channel_open alice
    wait_until_channel_open carol
    echo "alice pays carol"
    invoice=$($carol add_request 0.01 --lightning --memo "invoice" | jq -r ".lightning_invoice")
    screen -S alice_payment -dm -L -Logfile /tmp/alice/screen1.log $alice lnpay $invoice --timeout=600
    sleep 1
    unsettled=$($alice list_channels | jq '.[] | .local_unsettled_sent')
    if [[ "$unsettled" == "0" ]]; then
        echo 'enable_htlc_settle did not work (carol settled)'
        exit 1
    fi
    $carol stop
    ctx_id=$($bob close_channel $chan_id2 --force)
    new_blocks 1
    sleep 1
    new_blocks 150 # cltv before bob can broadcast
    # index of htlc
    if [ $TEST_SRK_CHANNELS != True ] ; then  # anchors
        output_index=2
    else  # srk
        output_index=0
    fi
    wait_until_spent $ctx_id $output_index
    new_blocks 1   # confirm 2nd stage.
    sleep 1
    new_blocks 100 # deep enough for is_deeply_mined (>20 confs)
    wait_until_htlcs_settled alice  # bob propagates the failure back once the HTLC-timeout tx is deeply mined
fi

if [[ $1 == "just_in_time" ]]; then
    bob_node=$($bob nodeid)
    $alice setconfig zeroconf_trusted_node $bob_node
    $alice setconfig use_recoverable_channels false
    wait_for_balance carol 1
    echo "carol opens channel with bob"
    $carol open_channel $bob_node 0.15 --password=''
    new_blocks 3
    wait_until_channel_open carol
    echo "carol pays alice"
    # note: set amount to 0.001 to test failure: 'payment too low'
    invoice=$($alice add_request 0.01 --lightning --memo "invoice" | jq -r ".lightning_invoice")
    success=$($carol lnpay $invoice | jq -r ".success")
    if [[ "$success" != "true" ]]; then
        echo "jit payment failed"
        exit 1
    fi
    # try again, multiple jit openings should work without issues
    new_blocks 3
    wait_for_chain_tip bob
    echo "carol pays alice again"
    invoice=$($alice add_request 0.04 --lightning --memo "invoice2" | jq -r ".lightning_invoice")
    success=$($carol lnpay $invoice | jq -r ".success")
    if [[ "$success" != "true" ]]; then
        echo "jit payment failed"
        exit 1
    fi
    alice_chan_count=$($alice list_channels | jq '. | length')
    if [[ "$alice_chan_count" != "2" ]]; then
        echo "alice should have two jit channels"
        exit 1
    fi
fi

if [[ $1 == "poc_stack_up" ]]; then
    poc_stack up
fi


if [[ $1 == "poc_stack_down" ]]; then
    poc_stack down
fi


if [[ $1 == "bolt11_hold_swap" ]]; then
    export PATH=$poc_electrum/env/bin:$PATH
    poc_stack restart-mint
    poc_user_init
    balance_before=$(poc_user_balance_sat)
    echo "user balance before the swap: $balance_before sat"
    new_blocks 1
    poc_swap
    summary=$poc_user_dir/swap.json
    jq -e '.status == "swapped"' $summary > /dev/null
    jq -e --argjson amount $poc_swap_amount '.ecash_amount_sat == $amount' $summary > /dev/null
    echo "swap status swapped, ecash amount $(jq -r '.ecash_amount_sat' $summary) sat"
    quote=$(jq -r '.quote' $summary)
    status=$(poc_quote_status $quote)
    echo "mint quote $quote: $status"
    echo "$status" | jq -e '.hold_state == "SETTLED"' > /dev/null
    echo "$status" | jq -e --argjson amount $poc_swap_amount '.amount_paid == $amount' > /dev/null
    funding_txid=$(jq -r '.funding_txid' $summary)
    claim_txid=$(jq -r '.claim_txid' $summary)
    new_blocks 1
    $bitcoin_cli getrawtransaction $claim_txid 1 | jq -e --arg txid $funding_txid '.vin[0].txid == $txid' > /dev/null
    echo "bob claimed the lockup: claim tx $claim_txid spends $funding_txid"
    onchain_amount=$(jq -r '.onchain_amount_sat' $summary)
    balance_after=$(poc_user_balance_sat)
    spent=$((balance_before - balance_after))
    fee=$((spent - onchain_amount))
    echo "user balance after the swap: $balance_after sat, spent $spent sat (lockup $onchain_amount + fee $fee)"
    if ((fee <= 0 || fee > 200000)); then
        echo "the user did not spend lockup + fee: spent $spent, lockup $onchain_amount, fee $fee"
        exit 1
    fi
fi


if [[ $1 == "bolt11_hold_swap_deadline" ]]; then
    export PATH=$poc_electrum/env/bin:$PATH
    echo "restart the mint with settle_margin_blocks 380 so settle_deadline <= locktime + 22"
    poc_stack restart-mint 380
    poc_user_init
    balance_before=$(poc_user_balance_sat)
    echo "user balance before the swap: $balance_before sat"
    new_blocks 1
    if poc_swap; then
        echo "the swap succeeded although the deadline check should have aborted it"
        exit 1
    fi
    summary=$poc_user_dir/swap.json
    jq -e '.status == "failed"' $summary > /dev/null
    jq -e '.error | test("settle_deadline")' $summary > /dev/null
    jq -e 'has("funding_txid") | not' $summary > /dev/null
    echo "the swap aborted on the deadline check: $(jq -r '.error' $summary)"
    payment_hash=$(jq -r '.payment_hash' $summary)
    if [[ -e $poc_user_dir/regtest/wallets/bolt11_hold_swaps/$payment_hash.json ]]; then
        echo "the funding tx was prepared, the recovery file exists"
        exit 1
    fi
    mempool_count=$($bitcoin_cli getrawmempool | jq 'length')
    if ((mempool_count != 0)); then
        echo "no funding tx may be broadcast, but the mempool holds $mempool_count txs"
        $bitcoin_cli getrawmempool
        exit 1
    fi
    balance_after=$(poc_user_balance_sat)
    if [[ $balance_before != $balance_after ]]; then
        echo "no funding tx may be broadcast, but the balance changed: $balance_before -> $balance_after"
        exit 1
    fi
    echo "no funding tx was broadcast: empty mempool, no recovery file, balance unchanged at $balance_after sat"
fi


if [[ $1 == "bolt11_hold_swap_offline" ]]; then
    export PATH=$poc_electrum/env/bin:$PATH
    poc_stack restart-mint
    poc_user_init
    balance_before=$(poc_user_balance_sat)
    echo "user balance before the swap: $balance_before sat"
    new_blocks 1
    poc_swap --exit-after-broadcast
    summary=$poc_user_dir/swap.json
    jq -e '.status == "funded"' $summary > /dev/null
    jq -e 'has("funding_txid")' $summary > /dev/null
    jq -e 'has("ecash_amount_sat") | not' $summary > /dev/null
    quote=$(jq -r '.quote' $summary)
    payment_hash=$(jq -r '.payment_hash' $summary)
    recovery=$poc_user_dir/regtest/wallets/bolt11_hold_swaps/$payment_hash.json
    if [[ ! -e $recovery ]]; then
        echo "the swap exited after the broadcast without a recovery file"
        exit 1
    fi
    watch=$poc_user_dir/regtest/wallets/bolt11_hold_swaps/$payment_hash.watch.json
    if [[ ! -e $watch ]]; then
        echo "the swap exited after the broadcast without a watch file"
        exit 1
    fi
    jq -e 'has("refund_privkey") | not' $watch > /dev/null
    jq -e 'has("mint_url") and has("lockup_address") and has("redeem_script")' $watch > /dev/null
    jq -e 'has("funding_txid") and has("funding_vout") and has("locktime")' $watch > /dev/null
    jq -e 'has("settle_deadline") and has("quote") and has("payment_hash")' $watch > /dev/null
    echo "the watch file $watch holds no private key"
    exported=$poc_user_dir/watch-exported.json
    BOLT11_HOLD_CLI_DIR=$poc_user_dir/cli "$poc_electrum/env/bin/python" \
        contrib/bolt11_hold_swap/bolt11_hold_swap.py export-watch \
        --recovery $recovery --out $exported > /dev/null
    jq -e --slurp '.[0] == .[1]' $watch $exported > /dev/null
    echo "export-watch derives the same watch file from the recovery file"
    echo "the user went offline after the funding broadcast, holding quote $quote"
    poc_wait_for_quote_state $quote HELD 30
    poc_watcher
    watches=$poc_user_dir/watch.json
    jq -e '.watches[0].status == "settled"' $watches > /dev/null
    jq -e --arg q $quote '.watches[0].quote == $q' $watches > /dev/null
    preimage=$(jq -r '.watches[0].preimage' $watches)
    claim_txid=$(jq -r '.watches[0].claim_txid' $watches)
    echo "the watcher extracted $preimage from claim tx $claim_txid and settled mint quote $quote"
    funding_txid=$(jq -r '.funding_txid' $summary)
    funding_vout=$(jq -r '.funding_vout' $watch)
    new_blocks 1
    $bitcoin_cli getrawtransaction $claim_txid 1 \
        | jq -e --arg txid $funding_txid --argjson vout $funding_vout \
            '.vin[0].txid == $txid and .vin[0].vout == $vout' > /dev/null
    echo "the claim tx $claim_txid spends the funding outpoint $funding_txid:$funding_vout"
    poc_wait_for_quote_state $quote SETTLED 60
    status=$(poc_quote_status $quote)
    echo "$status"
    echo "$status" | jq -e --argjson amount $poc_swap_amount '.amount_paid == $amount' > /dev/null
    minted=$(poc_mint $quote)
    jq -e --argjson amount $poc_swap_amount '.amount == $amount' <<< "$minted" > /dev/null
    echo "the user minted $(jq -r '.amount' <<< "$minted") sat ecash later"
    onchain_amount=$(jq -r '.onchain_amount_sat' $summary)
    balance_after=$(poc_user_balance_sat)
    spent=$((balance_before - balance_after))
    fee=$((spent - onchain_amount))
    echo "user balance after the swap: $balance_after sat, spent $spent sat (lockup $onchain_amount + fee $fee)"
    if ((fee <= 0 || fee > 200000)); then
        echo "the user did not spend lockup + fee: spent $spent, lockup $onchain_amount, fee $fee"
        exit 1
    fi
fi


if [[ $1 == "bolt11_hold_swap_held_deadline" ]]; then
    export PATH=$poc_electrum/env/bin:$PATH
    echo "restart the mint with settle_margin_blocks 300 so settle_deadline is about 130 blocks ahead"
    poc_stack restart-mint 300
    poc_user_init
    balance_before=$(poc_user_balance_sat)
    echo "user balance before the swap: $balance_before sat"
    new_blocks 1
    poc_swap --exit-after-broadcast
    summary=$poc_user_dir/swap.json
    jq -e '.status == "funded"' $summary > /dev/null
    quote=$(jq -r '.quote' $summary)
    payment_hash=$(jq -r '.payment_hash' $summary)
    deadline=$(jq -r '.settle_deadline' $summary)
    locktime=$(jq -r '.locktime' $summary)
    echo "quote $quote is funded, settle_deadline $deadline, onchain locktime $locktime, nobody settles it"
    new_blocks 1
    sleep 5
    new_blocks 1
    poc_wait_for_quote_state $quote HELD 30
    height=$($bitcoin_cli getblockcount)
    if ((deadline <= height)); then
        echo "settle_deadline $deadline is not ahead of height $height"
        exit 1
    fi
    echo "mining from height $height past settle_deadline $deadline"
    new_blocks $((deadline - height + 2))
    poc_wait_for_quote_state $quote CANCELLED 120
    status=$(poc_quote_status $quote)
    echo "$status"
    echo "$status" | jq -e '.hold_state == "CANCELLED"' > /dev/null
    current_height=$($bitcoin_cli getblockcount)
    if ((current_height <= deadline)); then
        echo "height $current_height is not past settle_deadline $deadline"
        exit 1
    fi
    wait_until_lnd_invoice_state $payment_hash CANCELED
    lnd_cli lookupinvoice $payment_hash | jq -e '[.htlcs[] | select(.state != "CANCELED")] | length == 0' > /dev/null
    echo "bob's lightning payment failed after the mint cancelled the held HTLCs"
    if poc_mint $quote > $poc_user_dir/mint-cancelled.json 2> $poc_user_dir/mint-cancelled.err; then
        echo "minting a cancelled quote succeeded"
        cat $poc_user_dir/mint-cancelled.json
        exit 1
    fi
    echo "minting the cancelled quote failed: $(cat $poc_user_dir/mint-cancelled.err)"
    funding_txid=$(jq -r '.funding_txid' $summary)
    watch=$poc_user_dir/regtest/wallets/bolt11_hold_swaps/$payment_hash.watch.json
    funding_vout=$(jq -r '.funding_vout' $watch)
    claim_txid=$(poc_lockup_spender $funding_txid $funding_vout 60)
    new_blocks 1
    claim=$($bitcoin_cli getrawtransaction $claim_txid 1)
    jq -e --arg txid $funding_txid --argjson vout $funding_vout \
        '.vin[0].txid == $txid and .vin[0].vout == $vout' <<< "$claim" > /dev/null
    preimage=$(jq -r '.vin[0].txinwitness[1]' <<< "$claim")
    preimage_hash=$(python3 -c \
        'import hashlib, sys; print(hashlib.sha256(bytes.fromhex(sys.argv[1])).hexdigest())' $preimage)
    if [[ $preimage_hash != $payment_hash ]]; then
        echo "bob's claim tx $claim_txid reveals $preimage, which is not the payment hash $payment_hash"
        exit 1
    fi
    echo "bob claimed the lockup: claim tx $claim_txid spends $funding_txid:$funding_vout" \
        "and reveals preimage $preimage"
    onchain_amount=$(jq -r '.onchain_amount_sat' $summary)
    balance_after=$(poc_user_balance_sat)
    lost=$((balance_before - balance_after))
    fee=$((lost - onchain_amount))
    echo "user balance after the deadline: $balance_after sat, lost $lost sat" \
        "(lockup $onchain_amount + fee $fee, no ecash was minted)"
    if ((fee < 0 || fee > 200000)); then
        echo "the user did not lose the lockup plus the funding fee: lost $lost," \
            "lockup $onchain_amount, fee $fee"
        exit 1
    fi
fi


if [[ $1 == "unixsockets" ]]; then
    # This looks different because it has to run the entire daemon
    # Test domain socket behavior
    ./run_electrum --regtest daemon -d --rpcsock=unix # Start daemon with unix domain socket
    ./run_electrum --regtest stop # Errors if it can't connect
    # Test custom socket path
    f=$(mktemp --dry-run)
    ./run_electrum --regtest daemon -d --rpcsock=unix --rpcsockpath=$f
    [ -S $f ] # filename exists and is socket
    ./run_electrum --regtest stop
    rm $f # clean up
    # Test for regressions in the ordinary TCP functionality.
    ./run_electrum --regtest daemon -d --rpcsock=tcp
    ./run_electrum --regtest stop
fi
