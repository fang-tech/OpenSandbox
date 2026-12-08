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
import argparse
import asyncio
import collections
import hashlib
import json
import os
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

parser = argparse.ArgumentParser()
parser.add_argument('--transport', choices=['h1', 'h2', 'direct'], default='h1')
transport = parser.parse_args().transport
routed = transport != 'direct'

os.environ['E2B_CONNECTION_RETRIES'] = '0'
from e2b import AsyncSandbox, Sandbox
from e2b import CommandExitException, FileNotFoundException, InvalidArgumentException, NotFoundException, TimeoutException, SandboxException
from e2b.sandbox.filesystem.filesystem import FileType
from e2b.sandbox.filesystem.watch_handle import FilesystemEventType

signal.alarm(170)
p = subprocess.Popen(['/fixture/devstack', '--real-envd'], stdout=subprocess.PIPE, text=True)
failures = []


def check(name, operation):
    try:
        operation()
        print('PASS ' + name, flush=True)
    except Exception as e:
        print('FAIL ' + name + ': ' + type(e).__name__ + ': ' + str(e), flush=True)
        failures.append(name)


def raises(exception, operation):
    try:
        result = operation()
    except exception:
        return
    raise AssertionError('expected %s, returned %r' % (exception.__name__, result))


def envd_connections():
    count = 0
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        with open(table) as f:
            for line in f.readlines()[1:]:
                fields = line.split()
                if fields[2].endswith(':C33F') and fields[3] == '01':
                    count += 1
    return count


def wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


try:
    c = json.loads(p.stdout.readline())
    options = dict(template=c['template'], api_url=c['api_url'], api_key=c['api_key'], retries=0, timeout=150)
    if transport == 'h2':
        ca = tempfile.NamedTemporaryFile('w', suffix='.pem', delete=False)
        ca.write(c['router_tls_ca'])
        ca.close()
        os.environ['SSL_CERT_FILE'] = ca.name
        options['sandbox_url'] = c['router_tls_url']
    else:
        options['sandbox_url'] = c['router_url'] if routed else 'http://127.0.0.1:49983'
        options['http_version'] = '1.1'
    print('TRANSPORT ' + transport + ' sandbox_url=' + options['sandbox_url'], flush=True)
    s = Sandbox.create(**options)
    print('PASS create', flush=True)
    home = '/home/user'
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
    path = home + '/e8-text'
    def text():
        s.files.write(path, 'synthetic α\n')
        assert s.files.read(path) == 'synthetic α\n'
        s.files.write(path, 'replaced')
        assert s.files.read(path) == 'replaced'
    check('text write read overwrite', text)
    def binary():
        data = bytes(range(256))
        s.files.write(home + '/e8-binary', data)
        assert bytes(s.files.read(home + '/e8-binary', format='bytes')) == data
    check('binary write read', binary)
    def missing():
        try:
            s.files.read(home + '/e8-does-not-exist')
        except NotFoundException:
            return
        raise AssertionError('expected missing file')
    check('missing path', missing)
    root = home + '/fs'
    def make_dir():
        assert s.files.make_dir(root + '/a/b') is True
        assert s.files.make_dir(root + '/a/b') is False
        raises(InvalidArgumentException, lambda: s.files.make_dir(path))
    check('make_dir new, existing and over file', make_dir)
    s.files.write(root + '/a/one.txt', '1')
    s.files.write(root + '/a/b/two.txt', '22')
    def listing():
        names = sorted(e.name for e in s.files.list(root + '/a'))
        assert names == ['b', 'one.txt'], names
        deep = sorted(e.path for e in s.files.list(root + '/a', depth=2))
        assert deep == [root + '/a/b', root + '/a/b/two.txt', root + '/a/one.txt'], deep
        s.files.make_dir(root + '/empty')
        assert s.files.list(root + '/empty') == []
        raises(InvalidArgumentException, lambda: s.files.list(root + '/a/one.txt'))
        raises(FileNotFoundException, lambda: s.files.list(root + '/missing'))
    check('list depth one and two, empty, file and missing', listing)
    def stat():
        assert s.files.exists(root + '/a/one.txt') and s.files.exists(root + '/a')
        assert not s.files.exists(root + '/missing')
        f = s.files.get_info(root + '/a/b/two.txt')
        assert (f.name, f.type, f.path, f.size, f.owner) == ('two.txt', FileType.FILE, root + '/a/b/two.txt', 2, 'user'), f
        d = s.files.get_info(root + '/a/b')
        assert (d.name, d.type, d.owner) == ('b', FileType.DIR, 'user'), d
        raises(FileNotFoundException, lambda: s.files.get_info(root + '/missing'))
    check('exists and get_info file, dir and missing', stat)
    def rename():
        e = s.files.rename(root + '/a/one.txt', root + '/a/uno.txt')
        assert e.path == root + '/a/uno.txt' and e.name == 'uno.txt', e
        assert not s.files.exists(root + '/a/one.txt')
        assert s.files.read(root + '/a/uno.txt') == '1'
        s.files.write(root + '/a/target.txt', 'target')
        assert s.files.rename(root + '/a/uno.txt', root + '/a/target.txt').path == root + '/a/target.txt'
        assert s.files.read(root + '/a/target.txt') == '1'
        raises(FileNotFoundException, lambda: s.files.rename(root + '/a/nope', root + '/a/nope2'))
    check('rename, onto existing file and missing source', rename)
    def remove():
        s.files.remove(root + '/a/target.txt')
        assert not s.files.exists(root + '/a/target.txt')
        s.files.remove(root + '/a')
        assert not s.files.exists(root + '/a')
        assert s.files.remove(root + '/missing') is None
    check('remove file, non-empty dir and missing', remove)
    def sync_watch():
        s.files.make_dir(root + '/w')
        h = s.files.watch_dir(root + '/w')
        s.files.write(root + '/w/x', '1')
        s.files.rename(root + '/w/x', root + '/w/y')
        s.files.remove(root + '/w/y')
        time.sleep(0.5)
        events = [(e.type, e.name) for e in h.get_new_events()]
        T = FilesystemEventType
        assert events == [(T.CREATE, 'x'), (T.CHMOD, 'x'), (T.WRITE, 'x'), (T.RENAME, 'x'), (T.CREATE, 'y'), (T.REMOVE, 'y')], events
        assert h.get_new_events() == []
        h.stop()
        try:
            h.get_new_events()
        except SandboxException:
            return
        raise AssertionError('events after stop')
    check('sync watch_dir create rename remove and stop', sync_watch)
    a = AsyncSandbox(sandbox_id=s.sandbox_id, sandbox_domain=s.sandbox_domain, envd_version=s._envd_version,
                     envd_access_token=s._envd_access_token, traffic_access_token=s.traffic_access_token,
                     connection_config=s.connection_config)
    def async_watch():
        async def run():
            await a.files.make_dir(root + '/aw')
            baseline = envd_connections()
            arrivals = []
            handle = await a.files.watch_dir(root + '/aw', on_event=lambda e: arrivals.append((time.monotonic(), e.type, e.name)), timeout=0)
            assert not routed or envd_connections() == baseline + 1
            lags = []
            for i in range(5):
                sent = time.monotonic()
                await a.files.write(root + '/aw/f%d' % i, 'x')
                while not any(n == 'f%d' % i for _, _, n in arrivals):
                    if time.monotonic() - sent > 2:
                        raise AssertionError('event f%d not delivered while stream open' % i)
                    await asyncio.sleep(0.01)
                lags.append(round(next(t for t, _, n in arrivals if n == 'f%d' % i) - sent, 3))
                await asyncio.sleep(0.3)
            print('OBSERVED async watch per-event lag seconds: ' + repr(lags), flush=True)
            await handle.stop()
            assert not routed or wait_for(lambda: envd_connections() == baseline, 3), 'router kept envd stream open after stop'
        asyncio.run(run())
    check('async watch_dir streams each event before the next write and stop releases upstream', async_watch)
    def flush():
        times = []
        start = time.monotonic()
        r = s.commands.run('for i in 1 2 3 4 5; do echo line$i; sleep 0.5; done', on_stdout=lambda line: times.append(time.monotonic() - start))
        assert r.stdout.split() == ['line1', 'line2', 'line3', 'line4', 'line5'], r.stdout
        offsets = [round(t, 2) for t in times]
        print('OBSERVED command stdout arrival offsets: ' + repr(offsets), flush=True)
        assert len(times) == 5 and times[0] < 1.0 and times[-1] - times[0] > 1.5, offsets
    check('command output streams incrementally', flush)
    def cancel():
        async def run():
            baseline = envd_connections()
            ticks = []
            ticker = await a.commands.run('while true; do echo tick; sleep 0.2; done', background=True, on_stdout=lambda line: ticks.append(time.monotonic()))
            sleeper = await a.commands.run('sleep 60', background=True)
            assert not routed or wait_for(lambda: envd_connections() == baseline + 2, 3), envd_connections()
            await sleeper.disconnect()
            released = time.monotonic()
            while routed and envd_connections() != baseline + 1:
                assert time.monotonic() - released < 3, 'disconnect did not release upstream: %d' % envd_connections()
                await asyncio.sleep(0.05)
            seen = len(ticks)
            await asyncio.sleep(1)
            assert len(ticks) >= seen + 3, 'sibling stream stalled after cancel: %d -> %d' % (seen, len(ticks))
            assert await a.files.exists(home)
            await a.commands.run('kill %d %d' % (sleeper.pid, ticker.pid))
            assert not routed or wait_for(lambda: envd_connections() == baseline, 5), envd_connections()
        asyncio.run(run())
    check('client cancel releases only its stream', cancel)
    def upload():
        data = os.urandom(64 << 20)
        digest = hashlib.sha256(data).hexdigest()
        start = time.monotonic()
        s.files.write(home + '/big.bin', data)
        up = time.monotonic() - start
        remote = s.commands.run('sha256sum ' + home + '/big.bin').stdout.split()[0]
        start = time.monotonic()
        back = hashlib.sha256(bytes(s.files.read(home + '/big.bin', format='bytes'))).hexdigest()
        down = time.monotonic() - start
        print('OBSERVED 64MiB upload %.2fs download %.2fs' % (up, down), flush=True)
        assert remote == digest and back == digest
    check('64 MiB upload and download intact', upload)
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
    if routed:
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
    def protocols():
        with open(c['router_tls_access_log']) as f:
            entries = [json.loads(line) for line in f]
        summary = collections.Counter((e['proto'], e['method'], e['path']) for e in entries)
        print('OBSERVED TLS front requests: ' + json.dumps(sorted([list(k) + [n] for k, n in summary.items()])), flush=True)
        print('OBSERVED TLS front client connections: %d' % len({e['remote'] for e in entries}), flush=True)
        if transport != 'h2':
            assert entries == [], entries
            return
        rpc = [e for e in entries if e['path'].startswith(('/process.', '/filesystem.'))]
        assert rpc and all(e['proto'] == 'HTTP/2.0' for e in rpc), rpc
        assert all(e['proto'] == 'HTTP/2.0' for e in entries if e['method'] == 'POST' and e['path'] == '/files')
        assert all(e['proto'] == 'HTTP/1.1' for e in entries if e['method'] == 'GET' and e['path'] == '/files')
        h2_connections = {e['remote'] for e in entries if e['proto'] == 'HTTP/2.0'}
        assert len(h2_connections) == 2, 'expected one HTTP/2 connection per SDK client: %s' % h2_connections
    check('negotiated protocol per request', protocols)
    if failures:
        raise AssertionError('failed checks: ' + ', '.join(failures))
finally:
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=15)
