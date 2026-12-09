import importlib.util
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relative_path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeServer:
    """Route local requests by method, path, headers and body."""

    def __init__(self, route):
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def respond(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                request = (self.command, self.path, self.headers, raw)
                server.requests.append(request)
                answer = route(*request)
                code, body = answer[:2]
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                for name, value in (answer[2] if len(answer) > 2 else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = respond
            do_POST = respond

            def log_message(self, *_args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.01), daemon=True
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()


def fields(data):
    # Independently walk protobuf wire types used by the OTLP logs schema.
    data = iter(data)

    def integer(first):
        value, shift = first & 127, 0
        while first & 128:
            first = next(data)
            shift += 7
            value |= (first & 127) << shift
        return value

    for tag in data:
        tag = integer(tag)
        number, kind = divmod(tag, 8)
        if kind == 0:
            value = integer(next(data))
        elif kind in (1, 2):
            count = 8 if kind == 1 else integer(next(data))
            value = bytes(next(data) for _ in range(count))
        else:
            raise AssertionError("unexpected protobuf wire type")
        yield number, value


def value(data):
    kind, raw = next(fields(data))
    if kind == 1:
        return raw.decode()
    if kind == 5:
        return [value(v) for _, v in fields(raw)]
    return raw


def attributes(items):
    result = {}
    for raw in items:
        pair = dict(fields(raw))
        result[pair[1].decode()] = value(pair[2])
    return result


def records(data):
    for _, group in fields(data):
        resource_and_scope = dict(fields(group))
        resource = attributes(raw for number, raw in fields(resource_and_scope[1]) if number == 1)
        for number, raw in fields(resource_and_scope[2]):
            if number != 2:
                continue
            record = list(fields(raw))
            single = dict(record)
            yield (
                single[12].decode(),
                single[10].hex(),
                attributes(v for n, v in record if n == 6),
                resource,
            )
