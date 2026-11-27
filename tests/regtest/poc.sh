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
    local pid=$1 timeout=${2:-300} start=$SECONDS ticks=0
    while kill -0 $pid 2> /dev/null; do
        if [[ -n $($bitcoin_cli getrawmempool | jq -r '.[0] // empty') ]]; then
            new_blocks 1
        fi
        if ((ticks > 0 && ticks % 25 == 0)); then
            echo "  ... $((SECONDS - start))s, the swap is still running"
        fi
        ticks=$((ticks + 1))
        if ((SECONDS - start > timeout)); then
            echo "the watched process did not finish in $((SECONDS - start)) s"
            kill $pid 2> /dev/null || true
            return 1
        fi
        sleep 0.2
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
    local funding_txid=$1 vout=$2 timeout=${3:-60} start=$SECONDS
    local spender
    while true; do
        spender=$($bitcoin_cli gettxspendingprevout \
            "[{\"txid\":\"$funding_txid\",\"vout\":$vout}]" | jq -r '.[0].spendingtxid // empty')
        if [[ -n $spender ]]; then
            echo $spender
            return 0
        fi
        if ((SECONDS - start > timeout)); then
            echo "the lockup outpoint $funding_txid:$vout was not spent in $((SECONDS - start)) s" >&2
            exit 1
        fi
        new_blocks 1 >&2
        sleep 0.5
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
    local quote=$1 expected=$2 timeout=${3:-90} start=$SECONDS
    while true; do
        state=$(poc_quote_status $quote | jq -r '.hold_state // empty')
        if [[ $state == "$expected" ]]; then
            return 0
        fi
        if ((SECONDS - start > timeout)); then
            echo "mint quote $quote stayed $state, not $expected, for $((SECONDS - start)) s"
            return 1
        fi
        sleep 0.2
    done
}

function poc_case_swap()
{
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
}

function poc_case_deadline_abort()
{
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
if [[ -e $poc_swaps_dir/$payment_hash.json ]]; then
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
}

function poc_case_offline()
{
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
recovery=$poc_swaps_dir/$payment_hash.json
if [[ ! -e $recovery ]]; then
    echo "the swap exited after the broadcast without a recovery file"
    exit 1
fi
watch=$poc_swaps_dir/$payment_hash.watch.json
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
}

function poc_case_held_deadline()
{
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
poc_wait_for_quote_state $quote HELD 30
new_blocks 1
height=$($bitcoin_cli getblockcount)
if ((deadline <= height)); then
    echo "settle_deadline $deadline is not ahead of height $height"
    exit 1
fi
funding_txid=$(jq -r '.funding_txid' $summary)
watch=$poc_swaps_dir/$payment_hash.watch.json
funding_vout=$(jq -r '.funding_vout' $watch)
echo "at height $height, waiting for bob to claim the lockup before onchain locktime $locktime"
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
height=$($bitcoin_cli getblockcount)
if ((deadline >= height)); then
    echo "mining from height $height past settle_deadline $deadline"
    new_blocks $((deadline - height + 2))
fi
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
}
