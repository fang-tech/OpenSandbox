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
import asyncio
import dataclasses
import datetime
import enum
import inspect
import time

ROOT = '/home/user/contract'
SANDBOX_ID = 'fixture-sandbox'
TOKEN = 'fixture-envd-access-token'


def plain(value):
    if dataclasses.is_dataclass(value):
        return plain(dataclasses.asdict(value))
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    return value


def outcome(call):
    try:
        return {'returned': plain(call())}
    except Exception as e:
        return {'raised': type(e).__name__, 'message': str(e)}


def by_path(entries):
    return sorted(entries, key=lambda e: e.path)


def make_dir(s, a, base):
    s.files.write(base + '/file', 'f')
    return {
        'new': outcome(lambda: s.files.make_dir(base + '/a/b')),
        'existing': outcome(lambda: s.files.make_dir(base + '/a/b')),
        'over_file': outcome(lambda: s.files.make_dir(base + '/file')),
    }


def list_dir(s, a, base):
    s.files.write(base + '/a/one.txt', '1')
    s.files.write(base + '/a/b/two.txt', '22')
    s.files.make_dir(base + '/empty')
    return {
        'depth_one': outcome(lambda: by_path(s.files.list(base + '/a'))),
        'depth_two': outcome(lambda: by_path(s.files.list(base + '/a', depth=2))),
        'empty': outcome(lambda: s.files.list(base + '/empty')),
        'file': outcome(lambda: s.files.list(base + '/a/one.txt')),
        'missing': outcome(lambda: s.files.list(base + '/missing')),
    }


def stat(s, a, base):
    s.files.write(base + '/f.txt', 'two')
    s.files.make_dir(base + '/d')
    return {
        'exists_file': outcome(lambda: s.files.exists(base + '/f.txt')),
        'exists_missing': outcome(lambda: s.files.exists(base + '/missing')),
        'get_info_file': outcome(lambda: s.files.get_info(base + '/f.txt')),
        'get_info_dir': outcome(lambda: s.files.get_info(base + '/d')),
        'get_info_missing': outcome(lambda: s.files.get_info(base + '/missing')),
    }


def rename(s, a, base):
    s.files.write(base + '/one.txt', '1')
    s.files.write(base + '/target.txt', 'target')
    return {
        'rename': outcome(lambda: s.files.rename(base + '/one.txt', base + '/uno.txt')),
        'onto_existing': outcome(lambda: s.files.rename(base + '/uno.txt', base + '/target.txt')),
        'target_content': outcome(lambda: s.files.read(base + '/target.txt')),
        'missing_source': outcome(lambda: s.files.rename(base + '/nope', base + '/nope2')),
    }


def remove(s, a, base):
    s.files.write(base + '/f', 'f')
    s.files.write(base + '/d/x', 'x')
    return {
        'file': outcome(lambda: s.files.remove(base + '/f')),
        'file_gone': outcome(lambda: s.files.exists(base + '/f')),
        'non_empty_dir': outcome(lambda: s.files.remove(base + '/d')),
        'dir_gone': outcome(lambda: s.files.exists(base + '/d')),
        'missing': outcome(lambda: s.files.remove(base + '/missing')),
    }


def watch_sync(s, a, base):
    s.files.make_dir(base)
    handle = s.files.watch_dir(base)
    s.files.write(base + '/x', '1')
    s.files.rename(base + '/x', base + '/y')
    s.files.remove(base + '/y')
    time.sleep(0.5)
    result = {
        'events': outcome(lambda: [(e.type, e.name) for e in handle.get_new_events()]),
        'drained': outcome(handle.get_new_events),
        'stop': outcome(handle.stop),
    }
    result['after_stop'] = outcome(handle.get_new_events)
    return result


async def watch_async(s, a, base):
    await a.files.make_dir(base)
    events = []
    handle = await a.files.watch_dir(base, on_event=lambda e: events.append((e.type, e.name)), timeout=0)
    for name in ('f0', 'f1', 'f2'):
        await a.files.write(base + '/' + name, 'x')
        deadline = time.monotonic() + 5
        while (name not in [n for _, n in events]) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    await handle.stop()
    return {'events': plain(events)}


SCENARIOS = {f.__name__: f for f in (make_dir, list_dir, stat, rename, remove, watch_sync, watch_async)}


def run(name, s):
    from e2b import AsyncSandbox
    a = AsyncSandbox(sandbox_id=s.sandbox_id, sandbox_domain=s.sandbox_domain, envd_version=s._envd_version,
                     envd_access_token=s._envd_access_token, traffic_access_token=s.traffic_access_token,
                     connection_config=s.connection_config)
    result = SCENARIOS[name](s, a, ROOT + '/' + name)
    if inspect.iscoroutine(result):
        result = asyncio.run(result)
    return result
