"""Exercise real fixture HTTP, streaming, config generation, and client history."""
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yaml

from mock_stack import ROOT, MOCK_ROUTER, RATES, catalog, client, complete, fixture_route, local_config, make_server


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = make_server(port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def post(self, body):
        return urlopen(Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=5)

    def test_health_page_catalog_and_models(self):
        for route in ["/", "/health", "/config", "/catalog", "/v1/models", "/events"]:
            with urlopen(self.base + route, timeout=5) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual(set(catalog()["openai"]["models"]), {"gpt-4o", "gpt-4o-mini"})

    def test_full_history_is_sent_and_reported(self):
        results = client(self.base + "/v1", ["First question", "Follow-up question"], "openai/gpt-4o-mini", "task-a")
        self.assertIn("received 1 history messages", results[0]["choices"][0]["message"]["content"])
        self.assertIn("received 3 history messages", results[1]["choices"][0]["message"]["content"])

    def test_router_fixture_parses_native_conversation_envelope(self):
        envelope = '<routes>Review route description</routes><conversation>' + json.dumps([
            {"role": "user", "content": "Review old code"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "Implement middleware"},
        ]) + '</conversation>'
        body = {"model": MOCK_ROUTER, "messages": [{"role": "user", "content": envelope}]}
        with self.post(body) as response:
            answer = json.load(response)
        self.assertEqual(json.loads(answer["choices"][0]["message"]["content"]), {"route": ["code_generation"]})

    def test_router_stub_has_four_predictable_routes(self):
        for prompt, route in [("review existing code", "code_review"), ("implement middleware", "code_generation"),
                              ("prove this theorem", "complex_reasoning"), ("what is Python?", "general_tasks")]:
            self.assertEqual(fixture_route([{"role": "user", "content": prompt}]), route)

    def test_sse_completion_and_usage(self):
        body = {"model": "openai/gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "hello"}]}
        with self.post(body) as response:
            self.assertEqual(response.headers["Content-Type"], "text/event-stream")
            events = response.read().decode().strip().split("\n\n")
        chunk, final = (json.loads(event.removeprefix("data: ")) for event in events[:2])
        self.assertEqual(chunk["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual(final["choices"][0]["finish_reason"], "stop")
        self.assertGreater(final["usage"]["total_tokens"], 0)
        self.assertEqual(events[2], "data: [DONE]")

    def test_invalid_models_bodies_and_missing_history(self):
        for body in [[], {"model": "unknown"}, {"model": "openai/gpt-4o-mini", "messages": []},
                     {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": []}]}]:
            with self.assertRaises(HTTPError) as error:
                self.post(body)
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(self.base + "/v1/chat/completions", b"broken", {"Content-Type": "application/json"}), timeout=5)
        self.assertEqual(error.exception.code, 400)

    def test_local_config_redirects_models_router_and_catalog(self):
        source = yaml.safe_load((ROOT / "config.yaml").read_text())
        cfg = local_config(source, "host.docker.internal")
        self.assertEqual(len(source["model_providers"]), 3)
        self.assertEqual(cfg["overrides"]["llm_routing_model"], MOCK_ROUTER)
        self.assertEqual(cfg["routing"]["session_ttl_seconds"], 600)
        for provider in cfg["model_providers"]:
            self.assertEqual(provider["base_url"], "http://host.docker.internal:8902/v1")
            self.assertEqual(provider["access_key"], "EMPTY")
        self.assertEqual(cfg["model_metrics_sources"][0]["url"], "http://host.docker.internal:8902/catalog")
        self.assertEqual(cfg["model_aliases"], source["model_aliases"])

    def test_failure_injection_is_real_http_503(self):
        server = make_server(port=0, fail_model="openai/gpt-4o")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hello"}]}
            request = Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=5)
            self.assertEqual(error.exception.code, 503)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_fake_usage_and_event_cost_consistency(self):
        body = {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "test pricing"}]}
        with self.post(body) as response:
            result = json.load(response)
        with urlopen(self.base + "/events", timeout=5) as response:
            event = json.load(response)["events"][-1]
        usage = result["usage"]
        self.assertEqual(usage["total_tokens"], usage["prompt_tokens"] + usage["completion_tokens"])
        rates = RATES[result["model"]]
        self.assertAlmostEqual(event["fixture_cost_usd"], (usage["prompt_tokens"] * rates[0] + usage["completion_tokens"] * rates[1]) / 1_000_000)
        self.assertNotIn("test pricing", json.dumps(event))


if __name__ == "__main__":
    unittest.main()
