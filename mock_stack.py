"""Local test doubles and a client for a native Plano routing configuration."""
from __future__ import annotations

import argparse
import html
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yaml

ROOT = Path(__file__).resolve().parent
UPSTREAM_REVISION = "72d42fc42bf4ed8f7affe5a7781f25b82dc8fa1d"
SCHEMA_URL = f"https://raw.githubusercontent.com/katanemo/plano/{UPSTREAM_REVISION}/config/plano_config_schema.yaml"
RATES = {
    "openai/gpt-4o-mini": (0.15, 0.60),
    "anthropic/claude-sonnet-4.5": (3.0, 15.0),
    "openai/gpt-4o": (2.5, 10.0),
}
MOCK_ROUTER = "plano/mock-router"
MAX_BODY = 1024 * 1024


def catalog() -> dict:
    """Return an artificial models.dev-shaped price fixture, USD per million."""
    providers: dict = {}
    for model, (input_rate, output_rate) in RATES.items():
        provider, name = model.split("/", 1)
        providers.setdefault(provider, {"models": {}})["models"][name] = {
            "id": name, "cost": {"input": input_rate, "output": output_rate}
        }
    return providers


def local_config(source: dict, host: str) -> dict:
    """Redirect every model and cost dependency to explicitly fake local services."""
    cfg = json.loads(json.dumps(source))
    for provider in cfg["model_providers"]:
        provider.update(base_url=f"http://{host}:8902/v1", access_key="EMPTY")
    cfg["model_providers"].append({
        "model": MOCK_ROUTER, "provider_interface": "openai",
        "base_url": f"http://{host}:8902/v1", "access_key": "EMPTY",
    })
    cfg["overrides"] = {"llm_routing_model": MOCK_ROUTER, "disable_signals": True}
    cfg["model_metrics_sources"] = [{
        "type": "cost", "provider": "models.dev",
        "url": f"http://{host}:8902/catalog", "refresh_interval": 60,
    }]
    return cfg


def fixture_route(messages: list[dict]) -> str:
    """Deterministic router stub; understands the pinned upstream prompt envelope."""
    prompt = messages[-1]["content"]
    match = re.search(r"<conversation>\s*(.*?)\s*</conversation>", prompt, re.S)
    if match:
        conversation = json.loads(match.group(1))
        prompt = next((m["content"] for m in reversed(conversation) if m["role"] == "user"), "")
    text = prompt.lower()
    if "review" in text:
        return "code_review"
    if any(word in text for word in ("implement", "refactor", "debug", "write a function", "middleware")):
        return "code_generation"
    if any(word in text for word in ("prove", "reason", "derive", "multi-step")):
        return "complex_reasoning"
    return "general_tasks"


def complete(payload: dict) -> dict:
    """Return a fake OpenAI chat completion; this function performs no routing."""
    if not isinstance(payload, dict):
        raise ValueError("Request must be a JSON object")
    model = payload.get("model")
    allowed = set(RATES) | {MOCK_ROUTER, "mock-router"}
    if model not in allowed:
        raise ValueError("Unknown mock model; use a model from /v1/models")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a nonempty array")
    if any(not isinstance(m, dict) or not isinstance(m.get("content"), str)
           or m.get("role") not in {"system", "developer", "user", "assistant", "tool"} for m in messages):
        raise ValueError("The fixture accepts text messages with valid roles only")
    if model in {MOCK_ROUTER, "mock-router"}:
        content = json.dumps({"route": [fixture_route(messages)]})
    else:
        last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        content = f"MOCK {model}: {last_user[:240]} (received {len(messages)} history messages)"
    prompt_tokens = max(1, sum(len(m["content"]) for m in messages) // 4)
    completion_tokens = max(1, len(content) // 4)
    return {
        "id": "chatcmpl-fixture-" + uuid.uuid4().hex,
        "object": "chat.completion", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    }


def cost_usd(result: dict) -> float:
    input_rate, output_rate = RATES.get(result["model"], (0.0, 0.0))
    usage = result["usage"]
    return (usage["prompt_tokens"] * input_rate + usage["completion_tokens"] * output_rate) / 1_000_000


def make_server(host: str = "127.0.0.1", port: int = 8902, fail_model: str | None = None):
    events: list[dict] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send_bytes(self, status: int, data: bytes, mime: str):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, status: int, body: dict):
            self.send_bytes(status, json.dumps(body).encode(), "application/json")

        def do_GET(self):
            if self.path == "/health":
                return self.send_json(200, {"status": "ok", "service": "mock upstream", "native_plano": False})
            if self.path == "/catalog":
                return self.send_json(200, catalog())
            if self.path == "/events":
                with lock:
                    return self.send_json(200, {"events": list(events)})
            if self.path == "/config":
                return self.send_bytes(200, (ROOT / "config.yaml").read_bytes(), "text/plain; charset=utf-8")
            if self.path == "/v1/models":
                return self.send_json(200, {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "fixture"} for m in [*RATES, MOCK_ROUTER]]})
            if self.path == "/":
                with lock:
                    rows = "".join(f"<tr><td>{html.escape(e['model'])}</td><td>{e['messages']}</td><td>{e['input_tokens']}</td><td>{e['output_tokens']}</td><td>${e['fixture_cost_usd']:.7f}</td></tr>" for e in events[-15:])
                rates = "".join(f"<tr><td>{html.escape(m)}</td><td>${a:.2f}</td><td>${b:.2f}</td></tr>" for m, (a, b) in RATES.items())
                page = f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Plano + Hermes routing lab</title><style>body{{font:17px system-ui;background:#101922;color:#e8eef4;max-width:980px;margin:48px auto;padding:0 24px;line-height:1.6}}h1{{font-size:40px}}a{{color:#89c9ff}}table{{border-collapse:collapse;width:100%;margin:16px 0 32px}}th,td{{text-align:left;padding:10px;border-bottom:1px solid #3b4c5b}}code,pre{{background:#233341;padding:4px 8px}}pre{{overflow:auto;padding:16px}}small{{color:#afc0ce}}</style><h1>Plano + Hermes routing lab</h1><p>Mock upstream and fixed pricing catalog are running. Responses are deterministic test doubles. Native Plano, Hermes, Redis and real model inference are not running in this page.</p><p>Use the native configuration to put Plano between a history-preserving client and these fixtures. The router stub supplies predictable route names; Plano itself must provide alias handling, price ordering, fallback and session affinity.</p><p><a href="/health">Health</a> · <a href="/config">Native live configuration</a> · <a href="/catalog">Fixed catalog</a> · <a href="/v1/models">Mock models</a> · <a href="/events">Observed mock calls</a></p><pre>python mock_stack.py config --host host.docker.internal\nplanoai up --docker config.local.yaml\npython mock_stack.py client</pre><h2>Artificial prices</h2><small>USD per million tokens. These fixture values are not fetched vendor prices.</small><table><tr><th>Model</th><th>Input</th><th>Output</th></tr>{rates}</table><h2>Observed mock calls</h2><small>Refresh after running a client. Usage is character-based approximation; cost is fixture arithmetic.</small><table><tr><th>Model</th><th>History messages</th><th>Input tokens</th><th>Output tokens</th><th>Fixture USD</th></tr>{rows or '<tr><td colspan="5">No completion requests yet.</td></tr>'}</table></html>"""
                return self.send_bytes(200, page.encode(), "text/html; charset=utf-8")
            self.send_json(404, {"error": {"message": "Unknown route"}})

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                return self.send_json(404, {"error": {"message": "Unknown route"}})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_BODY:
                    return self.send_json(413, {"error": {"message": "Body must be 1..1048576 bytes"}})
                payload = json.loads(self.rfile.read(size))
                result = complete(payload)
                if result["model"] == fail_model:
                    return self.send_json(503, {"error": {"message": "Injected mock provider failure"}})
            except (ValueError, KeyError, TypeError, UnicodeError) as exc:
                return self.send_json(400, {"error": {"message": str(exc)}})
            with lock:
                events.append({"model": result["model"], "messages": len(payload["messages"]),
                               "input_tokens": result["usage"]["prompt_tokens"],
                               "output_tokens": result["usage"]["completion_tokens"],
                               "fixture_cost_usd": cost_usd(result)})
                del events[:-100]
            if not payload.get("stream"):
                return self.send_json(200, result)
            chunk = {"id": result["id"], "object": "chat.completion.chunk", "created": result["created"], "model": result["model"],
                     "choices": [{"index": 0, "delta": result["choices"][0]["message"], "finish_reason": None}]}
            final = dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}], usage=result["usage"])
            body = ("data: " + json.dumps(chunk) + "\n\ndata: " + json.dumps(final) + "\n\ndata: [DONE]\n\n").encode()
            self.send_bytes(200, body, "text/event-stream")

    return ThreadingHTTPServer((host, port), Handler)


def client(base_url: str, prompts: list[str], model: str | None, affinity: str | None) -> list[dict]:
    """Resend history on every turn; affinity pins selection, not conversation state."""
    history: list[dict] = []
    results = []
    for prompt in prompts:
        history.append({"role": "user", "content": prompt})
        body = {"messages": history}
        if model:
            body["model"] = model
        headers = {"Content-Type": "application/json"}
        if affinity:
            headers["X-Model-Affinity"] = affinity
        request = Request(base_url.rstrip("/") + "/chat/completions", json.dumps(body).encode(), headers)
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
        history.append(result["choices"][0]["message"])
        results.append(result)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8902)
    serve.add_argument("--fail-model", choices=list(RATES))
    config = commands.add_parser("config")
    config.add_argument("--host", default="host.docker.internal")
    config.add_argument("--output", type=Path, default=Path("config.local.yaml"))
    commands.add_parser("validate", help="Validate both config modes against pinned upstream schema; requires network")
    chat = commands.add_parser("client")
    chat.add_argument("--base-url", default="http://127.0.0.1:12000/v1")
    chat.add_argument("--model", default="openai/gpt-4o-mini", help="Configured fallback model; native preferences can override it")
    chat.add_argument("--no-affinity", action="store_true")
    chat.add_argument("--affinity-id", default=None)
    chat.add_argument("prompts", nargs="*", default=["Implement a rate limiter middleware", "What is a Python decorator?"])
    args = parser.parse_args()
    if args.command == "serve":
        server = make_server(args.host, args.port, args.fail_model)
        print(f"Mock fixtures: http://{args.host}:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    elif args.command == "config":
        source = yaml.safe_load((ROOT / "config.yaml").read_text())
        args.output.write_text(yaml.safe_dump(local_config(source, args.host), sort_keys=False), encoding="utf-8")
        print(f"Wrote fake-services native Plano configuration: {args.output}")
    elif args.command == "validate":
        from jsonschema import Draft7Validator
        with urlopen(SCHEMA_URL, timeout=30) as response:
            schema = yaml.safe_load(response)
        source = yaml.safe_load((ROOT / "config.yaml").read_text())
        validator = Draft7Validator(schema)
        for label, cfg in [("live", source), ("local fixtures", local_config(source, "host.docker.internal"))]:
            validator.validate(cfg)
            print(f"PASS {label}: upstream schema {UPSTREAM_REVISION}")
    else:
        affinity = None if args.no_affinity else (args.affinity_id or str(uuid.uuid4()))
        try:
            for result in client(args.base_url, args.prompts, args.model, affinity):
                print(json.dumps({"model": result["model"], "affinity_id": affinity, "message": result["choices"][0]["message"], "usage": result.get("usage")}, indent=2))
        except (HTTPError, OSError) as exc:
            parser.exit(1, f"Client failed: {exc}\n")


if __name__ == "__main__":
    main()
