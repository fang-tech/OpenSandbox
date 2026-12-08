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
"""Prepare dependencies first, then execute without network, mounts or published ports."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import uuid

parser = argparse.ArgumentParser()
parser.add_argument('--envd', type=Path, required=True)
parser.add_argument('--work-dir', type=Path, required=True)
parser.add_argument('--transport', choices=['h1', 'h2', 'direct'], default='h1')
parser.add_argument('--capture-fixtures', type=Path, help='record sdk_contract fixtures into this directory instead of running check.py')
args = parser.parse_args()
if hashlib.sha256(args.envd.read_bytes()).hexdigest() != '2d4afdd91fee4fbb5c2de528e7d3488fd3ad33a89fc85f32feda98a06459c5a5':
    raise SystemExit('unexpected envd artifact')
args.work_dir.mkdir(parents=True, exist_ok=True)
context = args.work_dir / ('context-' + uuid.uuid4().hex)
context.mkdir()
component = Path(__file__).resolve().parents[2]
arch = subprocess.check_output(['docker', 'info', '--format', '{{.Architecture}}'], text=True).strip()
goarch = {'aarch64': 'arm64', 'x86_64': 'amd64'}[arch]
subprocess.run(['go', 'build', '-trimpath', '-o', str(context/'devstack'), './cmd/devstack'], cwd=component, env={**os.environ, 'GOTOOLCHAIN':'go1.26.11', 'GOOS':'linux', 'GOARCH':goarch, 'CGO_ENABLED':'0'}, check=True, timeout=120)
shutil.copyfile(args.envd, context/'envd')
shutil.copyfile(Path(__file__).with_name('check.py'), context/'check.py')
shutil.copytree(component/'tests'/'sdk_contract', context/'sdk_contract', ignore=shutil.ignore_patterns('fixtures', '__pycache__'))
(context/'Dockerfile').write_text('''FROM python:3.12-bookworm
RUN pip install --no-cache-dir e2b==2.62.1 && useradd --create-home user
COPY devstack envd check.py /fixture/
COPY sdk_contract /fixture/sdk_contract
RUN chmod 0555 /fixture/devstack /fixture/envd
ENV HOME=/home/user
ENTRYPOINT ["python", "/fixture/check.py"]
''')
image = 'e8-real-envd-' + uuid.uuid4().hex
name = image

def terminate(signum, _frame):
    raise SystemExit(128 + signum)

signal.signal(signal.SIGTERM, terminate)
try:
    subprocess.run(['docker', 'build', '-t', image, str(context)], check=True, timeout=300)
    command = [image, '--transport', args.transport]
    if args.capture_fixtures:
        command = ['--entrypoint', 'python', image, '/fixture/sdk_contract/capture.py', '/tmp/fixtures']
    subprocess.run(['docker', 'create', '--name', name, '--network=none', '--cap-drop=ALL', '--cap-add=SETUID', '--cap-add=SETGID', '--cap-add=DAC_OVERRIDE', '--cap-add=CHOWN', '--security-opt=no-new-privileges', '--pids-limit=128', '--memory=512m'] + command, check=True, timeout=30)
    info = json.loads(subprocess.check_output(['docker', 'inspect', name], text=True))[0]
    h = info['HostConfig']
    if h['NetworkMode'] != 'none' or h['Privileged'] or info['Mounts'] or h['PortBindings']:
        raise SystemExit('unexpected container isolation settings')
    print(json.dumps({'docker_vm_arch': arch, 'envd_arch':'linux/amd64', 'shim_arch':goarch, 'image': info['Image'], 'network':h['NetworkMode'], 'mounts':info['Mounts'], 'user': info['Config']['User'] or 'root', 'cap_add':h['CapAdd'], 'cap_drop':h['CapDrop'], 'privileged':h['Privileged'], 'security_opt':h['SecurityOpt'], 'ports':h['PortBindings']}), flush=True)
    subprocess.run(['docker', 'start', '-a', name], check=True, timeout=190)
    code = int(subprocess.check_output(['docker', 'inspect', '-f', '{{.State.ExitCode}}', name], text=True))
    if code:
        raise SystemExit(code)
    if args.capture_fixtures:
        args.capture_fixtures.mkdir(parents=True, exist_ok=True)
        subprocess.run(['docker', 'cp', name + ':/tmp/fixtures/.', str(args.capture_fixtures)], check=True, timeout=30)
finally:
    subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, check=False, timeout=30)
    subprocess.run(['docker', 'image', 'rm', image], stdout=subprocess.DEVNULL, check=False, timeout=30)
