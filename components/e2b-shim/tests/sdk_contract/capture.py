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
import signal
import subprocess
import sys

os.environ['E2B_CONNECTION_RETRIES'] = '0'
from e2b import Sandbox

sys.path.insert(0, str(Path(__file__).parent))
import filesystem_scenarios
from wire import Recorder

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
signal.alarm(170)
p = subprocess.Popen(['/fixture/devstack', '--real-envd'], stdout=subprocess.PIPE, text=True)
recorder = Recorder('127.0.0.1', 49983)
try:
    c = json.loads(p.stdout.readline())
    s = Sandbox.create(template=c['template'], api_url=c['api_url'], api_key=c['api_key'], sandbox_url=recorder.url,
                       http_version='1.1', retries=0, timeout=150)
    replacements = {s._envd_access_token: filesystem_scenarios.TOKEN, s.sandbox_id: filesystem_scenarios.SANDBOX_ID}
    for name in filesystem_scenarios.SCENARIOS:
        recorder.begin()
        result = filesystem_scenarios.run(name, s)
        fixture = {'scenario': name, 'sdk_version': '2.62.1', 'envd': '0.8.0 f32ee8a', 'http_version': '1.1',
                   'evidence': 'measured: unmodified SDK -> transparent recorder -> real envd, no router',
                   'sdk_result': result, 'transactions': recorder.take(replacements)}
        (out / (name + '.json')).write_text(json.dumps(fixture, ensure_ascii=False, indent=2) + '\n')
        print('CAPTURED %s: %d transactions' % (name, len(fixture['transactions'])), flush=True)
    assert s.kill()
finally:
    recorder.stop()
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=15)
