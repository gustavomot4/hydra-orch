"""Scoped loopback Responses transport for the CLI's plain function-tool profile.

The gateway currently drops native tools when hosted/custom tools are mixed in.
Keep the tested function protocol; execution and permissions remain in Codex.
No text is interpreted as a tool invocation here.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading

import httpx


def function_request(body, target, *, tools_admitted=False):
    if not isinstance(body, dict) or not isinstance(body.get('tools', []), list):
        raise ValueError('Formato de requisição inválido.')
    if body.get('model') != target:
        raise ValueError('Modelo diferente da rota selecionada.')
    allowed = {'model', 'input', 'instructions', 'tool_choice', 'parallel_tool_calls', 'reasoning',
               'stream', 'max_output_tokens', 'previous_response_id'}
    request = {k: v for k, v in body.items() if k in allowed}
    request['tools'] = [t for t in body.get('tools', []) if isinstance(t, dict) and t.get('type') == 'function']
    # The CLI can always read/edit through its sandboxed shell tool. Unsupported
    # freeform, hosted search and deferred discovery are deliberately not exposed.
    if not tools_admitted and not any(t.get('name') in {'exec_command', 'shell_command', 'shell'} for t in request['tools']):
        raise ValueError('O agente não forneceu uma ferramenta de execução compatível.')
    return request


@contextmanager
def codex_transport(base_url, upstream_key, target, *, accept_requested_model=False):
    delegate = secrets.token_urlsafe(32)
    stopped = threading.Event()
    observed = {'models': [], 'source': 'omniroute.responses'}
    admission = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != '/v1/responses' or not secrets.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + delegate):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 8 * 1024 * 1024:
                    raise ValueError('Tamanho inválido.')
                payload = function_request(json.loads(self.rfile.read(length)), target,tools_admitted=admission.is_set())
                admission.set()
            except (ValueError, TypeError, KeyError) as exc:
                # Keep errors machine-readable; never echo request bodies or keys.
                reason = str(exc) if isinstance(exc,ValueError) else 'Formato de requisição inválido.'
                observed['request_error'] = reason[:250]
                encoded=json.dumps({'error':{'message':'Hydra: '+reason[:250],'type':'invalid_request_error'}}).encode()
                self.send_response(400)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                return
            try:
                with httpx.Client(timeout=httpx.Timeout(60, connect=3)) as client:
                    with client.stream('POST', base_url.rstrip('/') + '/responses', json=payload,
                                       headers={'Authorization': 'Bearer ' + upstream_key, 'Accept-Encoding': 'identity'}) as response:
                        observed['http_status'] = response.status_code
                        self.send_response(response.status_code)
                        self.send_header('Content-Type', response.headers.get('Content-Type', 'application/json'))
                        self.send_header('Cache-Control', 'no-store')
                        self.end_headers()
                        pending = ''
                        last_model, last_effort = None, None
                        for chunk in response.iter_raw():
                            if stopped.is_set():
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            pending += chunk.decode('utf-8', errors='replace')
                            while '\n' in pending:
                                line, pending = pending.split('\n', 1)
                                if line.startswith('data: '):
                                    try:
                                        event = json.loads(line[6:])
                                        upstream = event.get('response') or {}
                                        model = upstream.get('model')
                                        if (isinstance(model, str) and (model != target or accept_requested_model)
                                                and model not in observed['models'] and len(observed['models']) < 50):
                                            observed['models'].append(model)
                                        if isinstance(model, str) and (model != target or accept_requested_model):
                                            reasoning = upstream.get('reasoning')
                                            effort = reasoning.get('effort') if isinstance(reasoning, dict) else None
                                            last_effort = effort or (last_effort if last_model == model else None)
                                            last_model = model
                                            observed['latest'] = (model, last_effort)
                                    except (ValueError, AttributeError, TypeError):
                                        pass
                            if len(pending) > 65536:
                                pending = ''
            except (httpx.HTTPError, OSError):
                self.close_connection = True

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/v1', delegate, observed
    finally:
        stopped.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
