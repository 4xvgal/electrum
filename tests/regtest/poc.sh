bitcoin_cli="bitcoin-cli -rpcuser=doggman -rpcpassword=donkey -rpcport=18554 -regtest"
function new_blocks()
{
    printf "mining $1 blocks\n"
    $bitcoin_cli generatetoaddress $1 $($bitcoin_cli getnewaddress) > /dev/null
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

poc_electrum=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
poc_root=$(cd "$poc_electrum/.." && pwd)
poc_user_dir=/tmp/poc-user
poc_user="./run_electrum --regtest -D $poc_user_dir"
poc_user_wallet=$poc_user_dir/regtest/wallets/default_wallet
poc_swaps_dir=$poc_user_dir/regtest/wallets/bolt11_hold_swaps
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
        --watch-dir $poc_swaps_dir \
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
