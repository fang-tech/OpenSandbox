# Copyright 2026 The OpenSandbox Authors
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import json
import os
from pathlib import Path
import sys

import pytest

os.environ['E2B_CONNECTION_RETRIES'] = '0'
from e2b import Sandbox
from e2b.connection_config import ConnectionConfig
from packaging.version import Version

sys.path.insert(0, str(Path(__file__).parent))
import filesystem_scenarios
from filesystem_scenarios import SANDBOX_ID, TOKEN
from wire import Replayer

FIXTURES = sorted((Path(__file__).parent / 'fixtures' / 'filesystem').glob('*.json'))
CONTRACT_HEADERS = ['content-type', 'connect-protocol-version', 'connect-timeout-ms', 'connect-content-encoding',
                    'connect-accept-encoding', 'authorization', 'x-access-token', 'e2b-sandbox-id', 'e2b-sandbox-port']


def contract(request):
    return {'method': request['method'], 'path': request['path'], 'body': request['body'],
            'headers': {k: request['headers'].get(k) for k in CONTRACT_HEADERS}}


def test_every_scenario_has_a_fixture():
    assert sorted(p.stem for p in FIXTURES) == sorted(filesystem_scenarios.SCENARIOS)


@pytest.mark.parametrize('path', FIXTURES, ids=lambda p: p.stem)
def test_sdk_matches_recorded_envd_exchange(path):
    fixture = json.loads(path.read_text())
    replayer = Replayer(fixture['transactions'])
    try:
        config = ConnectionConfig(api_key='fixture-api-key', sandbox_url=replayer.url, http_version='1.1',
                                  extra_sandbox_headers={'X-Access-Token': TOKEN, 'E2b-Sandbox-Id': SANDBOX_ID,
                                                         'E2b-Sandbox-Port': str(ConnectionConfig.envd_port)})
        s = Sandbox(sandbox_id=SANDBOX_ID, sandbox_domain=None, envd_version=Version('0.8.0'),
                    envd_access_token=TOKEN, traffic_access_token=None, connection_config=config)
        result = json.loads(json.dumps(filesystem_scenarios.run(fixture['scenario'], s)))
    finally:
        replayer.stop()
    assert [contract(r) for r in replayer.requests] == [contract(t['request']) for t in fixture['transactions']]
    assert result == fixture['sdk_result']
