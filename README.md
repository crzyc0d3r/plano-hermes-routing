# Plano + Hermes routing

A native Plano configuration that sends demanding reasoning and code generation
to Claude Sonnet 4.5, routine questions to GPT-4o mini, and qualified code-review
requests to the cheapest of Sonnet 4.5 and GPT-4o. Models use OpenRouter's
OpenAI-compatible API. A client keeps the conversation history and supplies a
task-specific affinity ID so successive calls can stay on the chosen model.

The client names GPT-4o mini as a valid fallback. At the pinned native revision,
the proxy validates that requested model, runs the configured preference router,
and uses the preference result when one is found. An explicit model is therefore
not a bypass for preferences in this configuration. Aliases likewise resolve the
fallback model; a matched preference can override them. To exercise aliases as
direct selection, use a configuration without `routing_preferences`.

The project includes local test doubles for the routing model, completion
providers and a models.dev-shaped price catalog. They make the integration
inspectable without credentials or model downloads. They do not implement
Plano's alias resolution, affinity, price ordering or provider fallback; those
behaviors belong to the native proxy.

```mermaid
flowchart LR
    C[Hermes or history-preserving client] -->|chat + X-Model-Affinity| P[Native Plano :12000]
    P --> R[Preference routing model]
    P <--> A[600-second affinity cache]
    P --> K[Price catalog]
    P -->|ordered eligible models + fallback| M[OpenRouter completion API]
    P --> O[planoai obs]
    F[Local fixture server :8902] -. optional substitute .-> R
    F -. fixed prices .-> K
    F -. deterministic completion .-> M
```

## Code map

| File | Responsibility |
|---|---|
| `config.yaml` | Native v0.4 configuration: OpenRouter providers, semantic aliases, four preference routes, per-route cheapest policy, affinity TTL and live pricing source. |
| `mock_stack.py` | Mock completion/router API, streaming responses, fixed price catalog, request counts/cost page, local-config generator, schema validation and history-preserving HTTP client. This is the single executable entry point. |
| `tests/test_mock_stack.py` | Real HTTP checks for streaming/errors, router prompt protocol, fixed-cost arithmetic, local config and full client history. |
| `requirements.txt` | YAML parsing and optional upstream schema validation. Core mock HTTP uses Python's standard library. |
| `.gitignore` | Keeps credentials, generated local config, logs and caches out of source control. |

## Run the local fixtures

Python 3.10 or later:

```powershell
python -m pip install -r requirements.txt
python -B -m unittest discover -s tests -v
python -B mock_stack.py serve
```

Open <http://127.0.0.1:8902/>. In another terminal, exercise the mock provider
directly with an explicit model:

```powershell
python -B mock_stack.py client --base-url http://127.0.0.1:8902/v1 --model openai/gpt-4o-mini "What is a decorator?" "Give another example"
```

The page shows one and then three history messages. The same affinity header is
sent, but the mock upstream does not act on it. This direct call tests the client
and upstream wire protocol, not native routing or affinity.

## Native proxy with fully local model fixtures

Install [Plano](https://github.com/katanemo/plano) and start Docker Desktop's Linux
engine first. The source/schema examined here correspond to Plano CLI 0.4.40 and
upstream revision `72d42fc42bf4ed8f7affe5a7781f25b82dc8fa1d`.
The CLI uses the shared container name `plano`; run this in an environment where
it will not replace another Plano session.

```powershell
python -m pip install planoai==0.4.40
python -B mock_stack.py validate
python -B mock_stack.py config --host host.docker.internal
```

For Docker to reach a host fixture on Windows, run the fixture server with
`python -B mock_stack.py serve --host 0.0.0.0` instead of the loopback-only default.
Use that bind only for a trusted local development network. Then:

```powershell
planoai up --docker config.local.yaml
python -B mock_stack.py client
python -B mock_stack.py client --no-affinity "What is a decorator?" "Implement rate limiter middleware"
python -B mock_stack.py client --no-affinity "Review existing code for clarity"
python -B mock_stack.py client --model reasoning-model "Hello"
planoai obs --pricing-url http://127.0.0.1:8902/catalog --pricing-provider models.dev
```

The first command should route the implementation to Sonnet and keep the later
definition on the same model. With `--no-affinity`, routine and implementation
prompts should route separately. Code review has two explicitly eligible models;
the artificial catalog ranks GPT-4o first. The mock router chooses routes by
keywords, so these are controlled integration fixtures, not model-quality tests.
The alias command demonstrates a valid alias on the input, but the stub's general
route can still choose mini; it does not prove direct alias selection.

To exercise native provider fallback, restart the fixture server with
`--fail-model openai/gpt-4o`, use a new affinity ID, and repeat the code-review
request. GPT-4o returns HTTP 503 and Sonnet is the next configured candidate.
The fixture tests prove the injected 503; native fallback still requires running
and checking this experiment through Plano.

`config.local.yaml` redirects every configured completion model and the routing
model to the local server. Its catalog is fixed and artificial. It retains
native aliases/preferences/affinity settings, and disables signal analysis.
The local router stub accepts the pinned native `<conversation>` prompt format
and returns route-name JSON inside an OpenAI completion response.

## Real providers and live pricing

Set `OPENROUTER_API_KEY` in the terminal environment; never put a real key in
`config.yaml`. Start the native proxy with `planoai up --docker config.yaml`.
This mode uses Plano's hosted default routing model and OpenRouter, and may incur
provider charges. Model availability must be checked on the chosen provider.

The live config reads the models.dev catalog hourly. Prices are matched by model
key, with an explicit catalog-key alias for Sonnet's differing version spelling.
Cheapest selection ranks the sum of input and output per-million rates, only
within that preference's qualified model list; it is not a measured request bill.
Missing catalog data ranks behind priced candidates in their declared order.
`planoai obs` estimates each request's USD cost using usage and catalog rates.

For multiple proxy replicas, change the native `routing.session_cache` block to:

```yaml
routing:
  session_ttl_seconds: 600
  session_cache:
    type: redis
    url: redis://localhost:6379
```

Point this at a reachable Redis instance. A container's localhost is its own
network namespace; on Docker Desktop use `host.docker.internal` for host Redis,
or the service name when both are in the same Docker network. A new task must use
a new affinity ID. Pinning does not store conversation content, guarantee a
provider KV-cache hit, or prevent failover when the selected provider fails.

## Connect Hermes

Install [Hermes Agent](https://github.com/NousResearch/hermes-agent) using its
platform instructions. In a separate test profile, run `hermes model`, select a
custom endpoint, use `http://127.0.0.1:12000/v1`, select
`openai/gpt-4o-mini` as the fallback model, and skip the local gateway API key (or
use the nonsecret placeholder `EMPTY` if the client requires one).

Current Hermes supports a per-conversation affinity-header name on a named
provider. The equivalent configuration in the test profile is:

```yaml
providers:
  plano:
    api: http://127.0.0.1:12000/v1
    api_key: EMPTY
    session_affinity_header: X-Model-Affinity
model:
  provider: custom:plano
  default: openai/gpt-4o-mini
  api_mode: chat_completions
```

Hermes supplies an opaque identifier that is stable for a conversation and changes
for a new conversation. Older versions may not support this field; the bundled
Python client explicitly controls the header. If Hermes runs in WSL and the
proxy runs on Windows, use a Windows host address reachable from WSL rather than
assuming localhost forwarding. Verify the endpoint from that environment first.
Hermes' explicit default is the same validated fallback used by the Python client;
the pinned native preference router can choose another model after validation.
This behavior was checked in source, not in a running native integration.

## Verification and limits

On 2026-12-07, both live and generated local configurations passed the pinned
upstream JSON Schema. Nine tests passed, including real local HTTP and SSE,
history propagation, invalid inputs, fixed cost arithmetic, deterministic routing
responses and injected provider failure. The fixture server and direct client
were run locally.

Native Plano runtime, Hermes execution, Redis affinity, real routing-model
inference, live OpenRouter calls and live price retrieval have **not been run**.
Docker's Linux engine was unavailable on the verification host. Schema validation
does not prove runtime configuration compatibility. Native affinity, aliases,
fallback, price ranking and observability require the native experiments above.
No provider cost savings, benchmark quality or production readiness is claimed.
Mock usage is estimated from character counts and events are kept in memory.

## Upstream references

- [Plano source and installation](https://github.com/katanemo/plano)
- [Pinned routing protocol source](https://github.com/katanemo/plano/blob/72d42fc42bf4ed8f7affe5a7781f25b82dc8fa1d/crates/brightstaff/src/router/orchestrator_model_v1.rs)
- [Pinned model validation and preference dispatch](https://github.com/katanemo/plano/blob/72d42fc42bf4ed8f7affe5a7781f25b82dc8fa1d/crates/brightstaff/src/handlers/llm/mod.rs)
- [Pinned configuration schema](https://github.com/katanemo/plano/blob/72d42fc42bf4ed8f7affe5a7781f25b82dc8fa1d/config/plano_config_schema.yaml)
- [Native routing guide](https://docs.planoai.dev/guides/llm_router.html)
- [Hermes provider configuration](https://hermes-agent.nousresearch.com/docs/integrations/providers)
- [Hermes conversation affinity configuration](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/configuring-models.md)
