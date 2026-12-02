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
"""Synthetic, bounded SDK exercise; run only in the disposable fixture container."""
import json
import os
import signal
import subprocess
import urllib.error
import urllib.request

os.environ['E2B_CONNECTION_RETRIES'] = '0'
from e2b import Sandbox
from e2b import CommandExitException, NotFoundException, TimeoutException, SandboxException

signal.alarm(100)
p = subprocess.Popen(['/fixture/devstack', '--real-envd'], stdout=subprocess.PIPE, text=True)
try:
    c = json.loads(p.stdout.readline())
    options = dict(template=c['template'], api_url=c['api_url'], sandbox_url=c['router_url'], api_key=c['api_key'], http_version='1.1', retries=0, timeout=60)
    s = Sandbox.create(**options)
    print('PASS create', flush=True)
    failures = []
    def check(name, operation):
        try:
            operation()
            print('PASS ' + name, flush=True)
        except Exception as e:
            print('FAIL ' + name + ': ' + type(e).__name__ + ': ' + str(e), flush=True)
            failures.append(name)
    def command():
        r = s.commands.run("printf 'e8-out'; printf 'e8-err' >&2")
        assert (r.stdout, r.stderr, r.exit_code) == ('e8-out', 'e8-err', 0)
        assert s.commands.run('id -un').stdout.strip() == 'user'
    check('stdout stderr exit-zero', command)
    def nonzero():
        try:
            s.commands.run('exit 7')
        except CommandExitException as e:
            assert e.exit_code == 7
        else:
            raise AssertionError('expected nonzero exception')
    check('exit-seven', nonzero)
    def timeout():
        try:
            s.commands.run('sleep 5', timeout=1)
        except TimeoutException:
            return
        raise AssertionError('expected timeout')
    check('SDK reports TimeoutException at command deadline', timeout)
    path = '/home/user/e8-text'
    def text():
        s.files.write(path, 'synthetic α\n')
        assert s.files.read(path) == 'synthetic α\n'
        s.files.write(path, 'replaced')
        assert s.files.read(path) == 'replaced'
    check('text write read overwrite', text)
    def binary():
        data = bytes(range(256))
        s.files.write('/home/user/e8-binary', data)
        assert bytes(s.files.read('/home/user/e8-binary', format='bytes')) == data
    check('binary write read', binary)
    def missing():
        try:
            s.files.read('/home/user/e8-does-not-exist')
        except NotFoundException:
            return
        raise AssertionError('expected missing file')
    check('missing path', missing)
    assert s.kill()
    print('PASS kill', flush=True)
    def after_kill():
        try:
            s.files.read(path)
        except SandboxException as e:
            assert str(e).startswith('503:'), str(e)
            print('OBSERVED post-kill router status 503', flush=True)
            return
        raise AssertionError('route still accessible after kill')
    check('route revoked after kill', after_kill)
    # The same daemon must never receive another allocation, even after kill.
    request = urllib.request.Request(c['api_url']+'/v2/sandboxes', data=b'{"templateID":"base","timeout":60}', headers={'X-API-KEY': c['api_key'], 'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=10):
            raise AssertionError('second allocation accepted')
    except urllib.error.HTTPError as e:
        with e:
            assert e.code == 409, e.code
            error_code = json.load(e)['error_code']
            assert error_code == 'lifecycle_conflict', error_code
    print('PASS second allocation rejected with 409 lifecycle_conflict', flush=True)
    if failures:
        raise AssertionError('failed checks: ' + ', '.join(failures))
finally:
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=15)
