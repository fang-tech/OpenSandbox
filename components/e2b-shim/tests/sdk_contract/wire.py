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
import base64
import email
import email.policy
import http.client
import json
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONNECT_STREAM = 'application/connect+json'
UNRECORDED_HEADERS = {'host', 'content-length', 'transfer-encoding', 'connection', 'keep-alive', 'date'}
UNFORWARDED_HEADERS = UNRECORDED_HEADERS | {'proxy-connection', 'te', 'trailer', 'upgrade', 'accept-encoding'}


def media_type(content_type):
    return (content_type or '').split(';')[0].strip().lower()


def encode_bytes(raw):
    try:
        return {'text': raw.decode('utf-8')}
    except UnicodeDecodeError:
        return {'base64': base64.b64encode(raw).decode('ascii')}


def decode_bytes(body):
    if body is None:
        return b''
    if 'json' in body:
        return json.dumps(body['json'], ensure_ascii=False).encode('utf-8')
    if 'text' in body:
        return body['text'].encode('utf-8')
    return base64.b64decode(body['base64'])


def split_frames(data):
    frames = []
    while len(data) >= 5 and len(data) >= 5 + int.from_bytes(data[1:5], 'big'):
        end = 5 + int.from_bytes(data[1:5], 'big')
        payload = data[5:end]
        frames.append({'flags': data[0], 'json': json.loads(payload) if payload else None})
        data = data[end:]
    return frames, data


def encode_frame(frame):
    payload = b'' if frame['json'] is None else json.dumps(frame['json'], ensure_ascii=False).encode('utf-8')
    return bytes([frame['flags']]) + len(payload).to_bytes(4, 'big') + payload


def multipart_parts(content_type, raw):
    message = email.message_from_bytes(b'Content-Type: ' + content_type.encode() + b'\r\n\r\n' + raw, policy=email.policy.HTTP)
    return [{'name': part.get_param('name', header='content-disposition'), 'filename': part.get_filename(),
             'content_type': part.get_content_type(), **encode_bytes(part.get_payload(decode=True))}
            for part in message.iter_parts()]


def decode_body(content_type, raw):
    if not raw:
        return None
    kind = media_type(content_type)
    if kind == 'application/json':
        return {'json': json.loads(raw)}
    if kind == CONNECT_STREAM:
        frames, rest = split_frames(raw)
        if rest:
            raise ValueError('truncated Connect frame')
        return {'frames': frames}
    if kind == 'multipart/form-data':
        return {'parts': multipart_parts(content_type, raw)}
    return encode_bytes(raw)


def request_record(handler, raw):
    headers = {k.lower(): v for k, v in handler.headers.items() if k.lower() not in UNRECORDED_HEADERS}
    if media_type(headers.get('content-type')) == 'multipart/form-data':
        headers['content-type'] = 'multipart/form-data; boundary=<boundary>'
    return {'method': handler.command, 'path': handler.path, 'headers': headers,
            'body': decode_body(handler.headers.get('Content-Type'), raw)}


def read_request_body(handler):
    if 'chunked' in handler.headers.get('Transfer-Encoding', '').lower():
        data = bytearray()
        while True:
            size = int(handler.rfile.readline().split(b';')[0], 16)
            if size == 0:
                while handler.rfile.readline() not in (b'\r\n', b'\n', b''):
                    pass
                return bytes(data)
            data += handler.rfile.read(size)
            handler.rfile.readline()
    return handler.rfile.read(int(handler.headers.get('Content-Length', '0')))


def write_chunk(handler, data):
    handler.wfile.write(b'%X\r\n%s\r\n' % (len(data), data))
    handler.wfile.flush()


def on_client_close(sock, done, callback):
    def watch():
        while not done.is_set():
            if select.select([sock], [], [], 0.1)[0]:
                try:
                    closed = sock.recv(1, socket.MSG_PEEK) == b''
                except OSError:
                    closed = True
                if closed:
                    callback()
                return
    threading.Thread(target=watch, daemon=True).start()


def redact(value, replacements):
    if isinstance(value, str):
        for secret, placeholder in replacements.items():
            value = value.replace(secret, placeholder)
        return value
    if isinstance(value, list):
        return [redact(v, replacements) for v in value]
    if isinstance(value, dict):
        return {k: redact(v, replacements) for k, v in value.items()}
    return value


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, handler):
        super().__init__(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:%d' % self.server_address[1]

    def stop(self):
        self.shutdown()
        self.server_close()


class Recorder:
    def __init__(self, upstream_host, upstream_port):
        self.upstream = (upstream_host, upstream_port)
        self.cond = threading.Condition()
        self.transactions = []
        self.completed = 0
        self.in_flight = 0
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def forward(self):
                recorder.forward(self)
            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = forward

        self.server = Server(Handler)
        self.url = self.server.url

    def settle(self):
        if not self.cond.wait_for(lambda: self.in_flight == 0, timeout=10):
            raise TimeoutError('requests still in flight')

    def begin(self):
        with self.cond:
            self.settle()
            self.transactions = []
            self.completed = 0

    def take(self, replacements):
        with self.cond:
            self.settle()
            return redact(self.transactions, replacements)

    def stop(self):
        self.server.stop()

    def forward(self, handler):
        raw = read_request_body(handler)
        record = {'request': request_record(handler, raw)}
        with self.cond:
            self.transactions.append(record)
            self.in_flight += 1
        connection = http.client.HTTPConnection(*self.upstream, timeout=60)
        try:
            headers = {k: v for k, v in handler.headers.items() if k.lower() not in UNFORWARDED_HEADERS}
            connection.request(handler.command, handler.path, body=raw, headers=headers)
            upstream = connection.getresponse()
            response_headers = {k.lower(): v for k, v in upstream.getheaders() if k.lower() not in UNRECORDED_HEADERS}
            record['response'] = response = {'status': upstream.status, 'headers': response_headers}
            handler.send_response(upstream.status)
            for k, v in response_headers.items():
                handler.send_header(k, v)
            if media_type(response_headers.get('content-type')) != CONNECT_STREAM:
                body = upstream.read()
                response['body'] = decode_body(response_headers.get('content-type'), body)
                handler.send_header('Content-Length', str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)
                return
            handler.send_header('Transfer-Encoding', 'chunked')
            handler.end_headers()
            response['frames'] = frames = []
            cancelled = threading.Event()
            done = threading.Event()

            def cancel():
                cancelled.set()
                connection.sock.shutdown(socket.SHUT_RDWR)
            on_client_close(handler.connection, done, cancel)
            pending = b''
            try:
                while True:
                    try:
                        data = upstream.read1(65536)
                    except (OSError, http.client.HTTPException):
                        break
                    if not data:
                        break
                    pending += data
                    parsed, pending = split_frames(pending)
                    with self.cond:
                        frames.extend({**f, 'after': self.completed} for f in parsed)
                    write_chunk(handler, data)
            except OSError:
                cancelled.set()
            finally:
                done.set()
            response['client_cancelled'] = cancelled.is_set()
            if cancelled.is_set():
                handler.close_connection = True
            else:
                write_chunk(handler, b'')
        finally:
            connection.close()
            with self.cond:
                self.completed += 1
                self.in_flight -= 1
                self.cond.notify_all()


class Replayer:
    def __init__(self, transactions):
        self.expected = transactions
        self.requests = []
        self.completed = 0
        self.cond = threading.Condition()
        replayer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def replay(self):
                replayer.replay(self)
            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = replay

        self.server = Server(Handler)
        self.url = self.server.url

    def stop(self):
        self.server.stop()

    def replay(self, handler):
        raw = read_request_body(handler)
        with self.cond:
            index = len(self.requests)
            self.requests.append(request_record(handler, raw))
        try:
            if index >= len(self.expected):
                handler.send_error(500, 'request beyond the recorded transactions')
                return
            response = self.expected[index]['response']
            handler.send_response(response['status'])
            for k, v in response['headers'].items():
                handler.send_header(k, v)
            if 'frames' not in response:
                body = decode_bytes(response.get('body'))
                handler.send_header('Content-Length', str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)
                return
            handler.send_header('Transfer-Encoding', 'chunked')
            handler.end_headers()
            for frame in response['frames']:
                with self.cond:
                    self.cond.wait_for(lambda: self.completed >= frame['after'], timeout=10)
                write_chunk(handler, encode_frame(frame))
            if not response['client_cancelled']:
                write_chunk(handler, b'')
                return
            closed = threading.Event()
            on_client_close(handler.connection, threading.Event(), closed.set)
            closed.wait(timeout=10)
            handler.close_connection = True
        finally:
            with self.cond:
                self.completed += 1
                self.cond.notify_all()
