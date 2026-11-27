import os
import shutil
import sys
import unittest
import subprocess
from typing import Mapping, Any


class RegtestShell(unittest.TestCase):

    @staticmethod
    def run_shell(args, timeout=30):
        process = subprocess.Popen(['tests/regtest/regtest.sh'] + args, stderr=subprocess.STDOUT, stdout=subprocess.PIPE, universal_newlines=True)
        for line in iter(process.stdout.readline, ''):
            sys.stdout.write(line)
            sys.stdout.flush()
        process.wait(timeout=timeout)
        process.stdout.close()
        assert process.returncode == 0


class TestLightning(RegtestShell):
    agents: Mapping[str, Mapping[str, Any]]

    def setUp(self):
        test_name = self.id().split('.')[-1]
        sys.stdout.write("***** %s ******\n" % test_name)
        # initialize and get funds
        for agent, config_options in self.agents.items():
            self.run_shell(['init', agent])
            for k, v in config_options.items():
                self.run_shell(['setconfig', agent, k, v])
        # mine a block so that funds are confirmed
        self.run_shell(['new_block'])
        # start daemons
        for agent in self.agents:
            self.run_shell(['start', agent])

    def tearDown(self):
        for agent in self.agents:
            self.run_shell(['stop', agent])


class TestUnixSockets(TestLightning):
    agents = {}

    def test_unixsockets(self):
        self.run_shell(['unixsockets'])


class TestLightningAB(TestLightning):
    agents = {
        'alice': {
            'test_force_disable_mpp': 'false',
            'test_force_mpp': 'true',
        },
        'bob': {
            'lightning_listen': 'localhost:9735',
        }
    }

    def test_collaborative_close(self):
        self.run_shell(['collaborative_close'])

    def test_breach(self):
        self.run_shell(['breach'])

    def test_extract_preimage(self):
        self.run_shell(['extract_preimage'])

    def test_redeem_received_htlcs(self):
        self.run_shell(['redeem_received_htlcs'])

    def test_redeem_offered_htlcs(self):
        self.run_shell(['redeem_offered_htlcs'])

    def test_breach_with_unspent_htlc(self):
        self.run_shell(['breach_with_unspent_htlc'])

    def test_breach_with_spent_htlc(self):
        self.run_shell(['breach_with_spent_htlc'])

    def test_lnwatcher_waits_until_fees_go_down(self):
        self.run_shell(['lnwatcher_waits_until_fees_go_down'])


SWAPSERVER_AGENTS = {
    'alice': {
        'use_gossip': 'false',
        'swapserver_url': 'http://localhost:5455',
        'nostr_relays': "''",
    },
    'bob': {
        'lightning_listen': 'localhost:9735',
        'plugins.swapserver.enabled': 'true',
        'plugins.swapserver.port': '5455',
        'nostr_relays': "''",
    }
}

LND_DOCKER_IMAGE = os.environ.get('LND_IMAGE', 'lightninglabs/lnd:v0.21.8-beta')


def _lnd_available() -> bool:
    if not shutil.which('docker'):
        return False
    return subprocess.run(['docker', 'image', 'inspect', LND_DOCKER_IMAGE],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


LND_AVAILABLE = _lnd_available()


class TestLightningSwapserver(TestLightning):
    agents = SWAPSERVER_AGENTS

    def test_swapserver_success_forward(self):
        self.run_shell(['swapserver_success_forward'])

    def test_swapserver_success_reverse(self):
        self.run_shell(['swapserver_success_reverse'])

    def test_swapserver_forceclose(self):
        self.run_shell(['swapserver_forceclose'])

    def test_swapserver_refund(self):
        self.run_shell(['swapserver_refund'])


class TestLightningSwapserverLnd(TestLightning):
    agents = {**SWAPSERVER_AGENTS, 'lnd': {}}

    @unittest.skipUnless(LND_AVAILABLE, f"docker or image {LND_DOCKER_IMAGE} not available")
    def test_swapserver_lnd_channel(self):
        self.run_shell(['swapserver_lnd_channel'])


class TestLightningSwapserverLndHold(TestLightning):
    agents = {
        'alice': SWAPSERVER_AGENTS['alice'],
        'bob': {**SWAPSERVER_AGENTS['bob'], 'test_force_mpp': 'true', 'test_force_disable_mpp': 'false'},
        'lnd': {},
    }

    @unittest.skipUnless(LND_AVAILABLE, f"docker or image {LND_DOCKER_IMAGE} not available")
    def test_swapserver_lnd_hold_invoice(self):
        self.run_shell(['swapserver_lnd_hold_invoice'], timeout=60)


class TestLightningWatchtower(TestLightning):
    agents = {
        'alice': {
        },
        'bob': {
            'lightning_listen': 'localhost:9735',
            'watchtower_url': 'http://wtuser:wtpassword@127.0.0.1:12345',
        },
        'carol': {
            'plugins.watchtower.enabled': 'true',
            'plugins.watchtower.server_user': 'wtuser',
            'plugins.watchtower.server_password': 'wtpassword',
            'plugins.watchtower.server_port': '12345',
        }
    }

    def test_watchtower(self):
        self.run_shell(['watchtower'])


class TestLightningABC(TestLightning):
    agents = {
        'alice': {
        },
        'bob': {
            'lightning_listen': 'localhost:9735',
            'lightning_forward_payments': 'true',
        },
        'carol': {
        }
    }

    def test_fw_fail_htlc(self):
        self.run_shell(['fw_fail_htlc'])


class TestLightningJIT(TestLightning):
    agents = {
        'alice': {
            'open_zeroconf_channels': 'true',
        },
        'bob': {
            'lightning_listen': 'localhost:9735',
            'lightning_forward_payments': 'true',
            'open_zeroconf_channels': 'true',
        },
        'carol': {
        }
    }

    def test_just_in_time(self):
        self.run_shell(['just_in_time'])


class TestLightningJITTrampoline(TestLightningJIT):
    agents = {
        'alice': {
            'use_gossip': 'false',
            'open_zeroconf_channels': 'true',
        },
        'bob': {
            'lightning_listen': 'localhost:9735',
            'lightning_forward_payments': 'true',
            'lightning_forward_trampoline_payments': 'true',
            'open_zeroconf_channels': 'true',
        },
        'carol': {
            'use_gossip': 'false',
        }
    }

POC_ELECTRUM = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
POC_ROOT = os.path.dirname(POC_ELECTRUM)
POC_STACK = os.path.join(POC_ROOT, 'scripts', 'poc-stack.sh')
POC_CASES = os.path.join(POC_ROOT, 'scripts', 'poc-case.sh')
POC_PYTHON = os.path.join(POC_ELECTRUM, 'env', 'bin', 'python')
POC_CDK_BINARIES = [
    os.path.join(POC_ROOT, 'cdk', 'target', 'debug', 'cdk-mintd'),
    os.path.join(POC_ROOT, 'cdk', 'target', 'debug', 'cdk-payment-processor'),
    os.path.join(POC_ROOT, 'cdk', 'target', 'debug', 'examples', 'bolt11-hold-mint'),
]


def _poc_stack_available() -> bool:
    if not (LND_AVAILABLE and shutil.which('cargo') and shutil.which('bitcoind')):
        return False
    if not (os.access(POC_STACK, os.X_OK) and os.access(POC_CASES, os.X_OK)):
        return False
    if not os.access(POC_PYTHON, os.X_OK):
        return False
    return all(os.access(binary, os.X_OK) for binary in POC_CDK_BINARIES)


POC_STACK_AVAILABLE = _poc_stack_available()


@unittest.skipUnless(
    POC_STACK_AVAILABLE and os.environ.get('POC_E2E'),
    "set POC_E2E=1 and run 'POC_E2E=1 ./env/bin/python -m unittest tests.regtest.TestBolt11HoldSwap' "
    f"on its own; it reuses or brings up the bolt11_hold stack in {POC_ROOT} and leaves it up "
    "for the next run. Single cases: scripts/poc-case.sh happy|auto|offline|held|abort|m1"
)
class TestBolt11HoldSwap(RegtestShell):

    @staticmethod
    def run_case(name, timeout=300):
        process = subprocess.Popen([POC_CASES, name], stderr=subprocess.STDOUT, stdout=subprocess.PIPE, universal_newlines=True)
        for line in iter(process.stdout.readline, ''):
            sys.stdout.write(line)
            sys.stdout.flush()
        process.wait(timeout=timeout)
        process.stdout.close()
        assert process.returncode == 0

    @classmethod
    def setUpClass(cls):
        cls.run_case('stack', timeout=450)

    def test_swap_onchain_btc_for_ecash(self):
        self.run_case('happy')

    def test_deadline_check_aborts_before_funding(self):
        self.run_case('abort')

    def test_held_quote_is_cancelled_after_the_deadline(self):
        self.run_case('held')

    def test_user_offline_swap_is_settled_by_the_watcher(self):
        self.run_case('offline')

    def test_mint_settles_the_lockup_without_a_watcher(self):
        self.run_case('auto')
