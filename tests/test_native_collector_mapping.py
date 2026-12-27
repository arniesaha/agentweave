from __future__ import annotations

import base64
import gzip
import importlib.util
import json
import queue
import socket
import subprocess
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "deploy/k8s/monitoring/otel-collector.yaml"
FANOUT = MANIFEST.with_name("otel-collector-langfuse-fanout.yaml")
both_configs = pytest.mark.parametrize("manifest", [MANIFEST, FANOUT], ids=["base", "fanout"])
FIXTURE = ROOT / "tests/fixtures/openclaw-native-model-call-usage.json"
COLLECTOR_IMAGE = "otel/opentelemetry-collector-contrib:0.126.0"
TEST_AUTH = "synthetic-loopback-only"
PROBE = ROOT / "scripts/verify-native-collector-mapping.py"


def mapping_probe():
    """Load the standalone probe without making scripts a Python package."""
    assert PROBE.is_file(), "Task 3 must provide the native collector mapping probe"
    spec = importlib.util.spec_from_file_location("verify_native_collector_mapping", PROBE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def any_value(value: str | int) -> dict[str, str]:
    return {"intValue": str(value)} if isinstance(value, int) else {"stringValue": value}


def tempo_span(name: str, trace_id: str, attributes: dict[str, str | int]) -> dict:
    return {
        "traceId": trace_id,
        "spanId": "0123456789abcdef",
        "name": name,
        "attributes": [{"key": key, "value": any_value(value)} for key, value in attributes.items()],
    }


def synthetic_tempo_trace(trace_id: str) -> dict:
    """The exact safe trace contract sent by the Task 3 probe."""
    native_resource = {"attributes": [{"key": "service.name", "value": any_value("openclaw")}]}
    other_resource = {"attributes": [{"key": "service.name", "value": any_value("other-runtime")}]}
    cached = {
        "agentweave.probe.case": "cached",
        "openclaw.provider": "cached-provider",
        "gen_ai.request.model": "cached-model",
        "gen_ai.usage.input_tokens": 100,
        "gen_ai.usage.output_tokens": 25,
        "gen_ai.usage.cache_read.input_tokens": 50,
        "gen_ai.usage.cache_creation.input_tokens": 8,
        "prov.harness": "openclaw",
        "prov.source": "native",
        "prov.llm.provider": "cached-provider",
        "prov.llm.model": "cached-model",
        "prov.llm.prompt_tokens": 100,
        "prov.llm.completion_tokens": 25,
        "tokens.cache_read": 50,
        "tokens.cache_write": 8,
        "openclaw.session.correlation_id": "hmac-sha256:v1:probe-key:cached-session",
        "prov.session.id": "hmac-sha256:v1:probe-key:cached-session",
    }
    no_cache = {
        "agentweave.probe.case": "no-cache",
        "openclaw.provider": "no-cache-provider",
        "openclaw.model": "fallback-model",
        "gen_ai.usage.input_tokens": 12,
        "gen_ai.usage.output_tokens": 3,
        "prov.harness": "openclaw",
        "prov.source": "native",
        "prov.llm.provider": "no-cache-provider",
        "prov.llm.model": "fallback-model",
        "prov.llm.prompt_tokens": 12,
        "prov.llm.completion_tokens": 3,
    }
    existing_target = {
        "agentweave.probe.case": "existing-target",
        "openclaw.provider": "existing-provider",
        "gen_ai.request.model": "replacement-must-not-win",
        "gen_ai.usage.input_tokens": 9,
        "gen_ai.usage.output_tokens": 2,
        "prov.llm.model": "existing-model",
        "prov.harness": "openclaw",
        "prov.source": "native",
        "prov.llm.provider": "existing-provider",
        "prov.llm.prompt_tokens": 9,
        "prov.llm.completion_tokens": 2,
        "openclaw.session.correlation_id": "hmac-sha256:v1:probe-key:replacement-must-not-win",
        "prov.session.id": "hmac-sha256:v1:probe-key:existing-session",
    }
    usage = {"agentweave.probe.case": "native-usage", "gen_ai.usage.input_tokens": 77, "openclaw.provider": "usage-provider"}
    unrelated = {
        "agentweave.probe.case": "unrelated",
        "openclaw.provider": "other-provider",
        "gen_ai.request.model": "other-model",
        "gen_ai.usage.input_tokens": 44,
        "gen_ai.usage.output_tokens": 4,
        "openclaw.content.input_messages": "harmless-content-marker",
    }
    return {
        "batches": [
            {"resource": native_resource, "scopeSpans": [{"spans": [
                tempo_span("openclaw.model.call", trace_id, cached),
                tempo_span("openclaw.model.call", trace_id, no_cache),
                tempo_span("openclaw.model.call", trace_id, existing_target),
                tempo_span("openclaw.model.usage", trace_id, usage),
            ]}]},
            {"resource": other_resource, "scopeSpans": [{"spans": [
                tempo_span("openclaw.model.call", trace_id, unrelated),
            ]}]},
        ]
    }


def span_attributes(trace: dict, case: str) -> dict[str, str | int]:
    for batch in trace["batches"]:
        for scoped in batch["scopeSpans"]:
            for span in scoped["spans"]:
                attributes = {
                    attr["key"]: int(attr["value"]["intValue"])
                    if "intValue" in attr["value"]
                    else attr["value"]["stringValue"]
                    for attr in span["attributes"]
                }
                if attributes.get("agentweave.probe.case") == case:
                    return attributes
    raise AssertionError(f"missing synthetic span case {case}")


def test_assert_mapped_trace_accepts_exact_mapped_synthetic_trace():
    mapping_probe().assert_mapped_trace(synthetic_tempo_trace("a" * 32), "a" * 32)


def test_assert_mapped_trace_accepts_tempo_base64_trace_id():
    trace_id = "00112233445566778899aabbccddeeff"
    trace = synthetic_tempo_trace(trace_id)
    encoded_id = base64.b64encode(bytes.fromhex(trace_id)).decode()
    for batch in trace["batches"]:
        for scoped in batch["scopeSpans"]:
            for span in scoped["spans"]:
                span["traceId"] = encoded_id

    mapping_probe().assert_mapped_trace(trace, trace_id)


@pytest.mark.parametrize(
    ("span_name", "key", "wrong_value"),
    [
        ("cached", "prov.llm.provider", "wrong-provider"),
        ("cached", "prov.llm.model", "wrong-model"),
        ("cached", "prov.harness", "wrong-harness"),
        ("cached", "prov.source", "wrong-source"),
        ("cached", "prov.llm.prompt_tokens", 101),
        ("cached", "prov.llm.completion_tokens", 26),
        ("cached", "tokens.cache_read", 51),
        ("cached", "tokens.cache_write", 9),
        ("cached", "openclaw.session.correlation_id", "hmac-sha256:v1:probe-key:wrong-session"),
        ("cached", "prov.session.id", "hmac-sha256:v1:probe-key:wrong-session"),
        ("cached", "openclaw.provider", "changed-source-provider"),
        ("cached", "gen_ai.request.model", "changed-source-model"),
        ("cached", "gen_ai.usage.input_tokens", 101),
        ("cached", "gen_ai.usage.output_tokens", 26),
        ("cached", "gen_ai.usage.cache_read.input_tokens", 51),
        ("cached", "gen_ai.usage.cache_creation.input_tokens", 9),
        ("no-cache", "prov.llm.model", "wrong-fallback"),
        ("no-cache", "prov.harness", "wrong-harness"),
        ("no-cache", "prov.source", "wrong-source"),
        ("no-cache", "prov.llm.provider", "wrong-provider"),
        ("no-cache", "prov.llm.prompt_tokens", 13),
        ("no-cache", "prov.llm.completion_tokens", 4),
        ("no-cache", "openclaw.model", "changed-fallback-source"),
        ("existing-target", "prov.llm.model", "replacement-must-not-win"),
        ("existing-target", "prov.harness", "wrong-harness"),
        ("existing-target", "prov.source", "wrong-source"),
        ("existing-target", "prov.llm.provider", "wrong-provider"),
        ("existing-target", "prov.llm.prompt_tokens", 10),
        ("existing-target", "prov.llm.completion_tokens", 3),
        ("existing-target", "openclaw.session.correlation_id", "hmac-sha256:v1:probe-key:wrong-source"),
        ("existing-target", "prov.session.id", "hmac-sha256:v1:probe-key:wrong-existing-target"),
        ("existing-target", "gen_ai.usage.input_tokens", 10),
        ("existing-target", "gen_ai.usage.output_tokens", 3),
        ("native-usage", "gen_ai.usage.input_tokens", 78),
        ("native-usage", "openclaw.provider", "changed-usage-provider"),
        ("unrelated", "openclaw.provider", "changed-other-provider"),
        ("unrelated", "gen_ai.request.model", "changed-other-model"),
        ("unrelated", "gen_ai.usage.input_tokens", 45),
        ("unrelated", "gen_ai.usage.output_tokens", 5),
        ("unrelated", "openclaw.content.input_messages", "changed-content-marker"),
    ],
)
def test_assert_mapped_trace_rejects_each_wrong_mapped_value(span_name, key, wrong_value):
    trace = synthetic_tempo_trace("b" * 32)
    attributes = span_attributes(trace, span_name)
    attributes[key] = wrong_value
    for batch in trace["batches"]:
        for scoped in batch["scopeSpans"]:
            for span in scoped["spans"]:
                if any(
                    attr["key"] == "agentweave.probe.case"
                    and attr["value"]["stringValue"] == span_name
                    for attr in span["attributes"]
                ):
                    span["attributes"] = [{"key": name, "value": any_value(value)} for name, value in attributes.items()]
    with pytest.raises(AssertionError):
        mapping_probe().assert_mapped_trace(trace, "b" * 32)


def test_assert_mapped_trace_rejects_content_leak_or_mutated_untouched_spans():
    trace = synthetic_tempo_trace("c" * 32)
    cached = next(
        span
        for batch in trace["batches"]
        for scoped in batch["scopeSpans"]
        for span in scoped["spans"]
        if any(attr["key"] == "agentweave.probe.case" and attr["value"]["stringValue"] == "cached" for attr in span["attributes"])
    )
    cached["attributes"].append({"key": "openclaw.content.input_messages", "value": any_value("harmless-content-marker")})
    with pytest.raises(AssertionError):
        mapping_probe().assert_mapped_trace(trace, "c" * 32)


def test_assert_mapped_trace_rejects_raw_openclaw_session_id():
    trace = synthetic_tempo_trace("c" * 32)
    no_cache = next(
        span
        for batch in trace["batches"]
        for scoped in batch["scopeSpans"]
        for span in scoped["spans"]
        if any(attr["key"] == "agentweave.probe.case" and attr["value"]["stringValue"] == "no-cache" for attr in span["attributes"])
    )
    no_cache["attributes"].append(
        {"key": "openclaw.session_id", "value": any_value("raw-session-id-must-not-export")},
    )
    with pytest.raises(AssertionError):
        mapping_probe().assert_mapped_trace(trace, "c" * 32)


def test_fetch_trace_never_exceeds_its_deadline(monkeypatch):
    probe = mapping_probe()
    clock = iter((0.0, 59.5, 59.75, 60.0))
    request_timeouts: list[float] = []
    sleeps: list[float] = []

    def timeout(*args, **kwargs):
        request_timeouts.append(kwargs["timeout"])
        raise TimeoutError

    monkeypatch.setattr(probe.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(probe.time, "sleep", sleeps.append)
    monkeypatch.setattr(probe.urllib.request, "urlopen", timeout)

    with pytest.raises(RuntimeError, match="within 60 seconds"):
        probe.fetch_trace("e" * 32)

    assert request_timeouts == [0.5]
    assert sleeps == [0.25]


def collector_config(manifest: Path = MANIFEST) -> str:
    """Extract the ConfigMap literal without parsing a different YAML shape."""
    lines = manifest.read_text().splitlines(keepends=True)
    start = lines.index("  collector.yaml: |\n") + 1
    body: list[str] = []
    for line in lines[start:]:
        if line.startswith("---"):
            break
        body.append(line)
    return textwrap.dedent("".join(body))


def test_fanout_keeps_base_processors_and_pipeline_order():
    # Both ConfigMaps must remain independently applicable. Catch drift even
    # in guards and deletion rules outside the synthetic fixture.
    def processing(config):
        definitions = config.split("\nprocessors:\n")[1].split("\nexporters:\n")[0]
        order = [line.strip() for line in config.splitlines() if line.strip().startswith("processors: [")]
        return definitions, order

    assert f"image: {COLLECTOR_IMAGE}" in MANIFEST.read_text()
    assert processing(collector_config(FANOUT)) == processing(collector_config())


def local_collector_config(manifest: Path, receiver_port: int, grpc_port: int, capture_port: int) -> str:
    """Keep the real pipelines, with distinct loopback OTLP/JSON capture paths."""
    endpoints = {
        "0.0.0.0:4318": f"127.0.0.1:{receiver_port}",
        "0.0.0.0:4317": f"127.0.0.1:{grpc_port}",
        "http://tempo.monitoring.svc.cluster.local:4318": f"http://127.0.0.1:{capture_port}",
    }
    if manifest == FANOUT:
        endpoints["http://langfuse-v3-web.apps.svc.cluster.local:3000/api/public/otel"] = (
            f"http://127.0.0.1:{capture_port}/api/public/otel"
        )
    config = collector_config(manifest)
    # Fail before launching a host-network container if any endpoint changed.
    configured = [line.strip() for line in config.splitlines() if "endpoint:" in line]
    assert configured == [f"endpoint: {original}" for original in endpoints]
    for original, local in endpoints.items():
        encoding = "\n    encoding: json" if original.startswith("http://") else ""
        config = config.replace(f"endpoint: {original}", f"endpoint: {local}{encoding}")
    assert ".svc.cluster.local" not in config
    return config


def loopback_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


@both_configs
def test_local_collector_config_has_only_loopback_receivers(manifest):
    config = local_collector_config(manifest, receiver_port=43180, grpc_port=43181, capture_port=43182)

    assert "endpoint: http://127.0.0.1:43182" in config
    assert "endpoint: 127.0.0.1:43180" in config
    assert "endpoint: 127.0.0.1:43181" in config
    assert "endpoint: 0.0.0.0:4318" not in config
    assert "endpoint: 0.0.0.0:4317" not in config


def fixture_attributes() -> dict[str, object]:
    fixture = json.loads(FIXTURE.read_text())
    resource_span = fixture["resourceSpans"][0]
    span = resource_span["scopeSpans"][0]["spans"][0]
    attributes: dict[str, object] = {}
    for attribute in span["attributes"]:
        value = attribute["value"]
        attributes[attribute["key"]] = int(value["intValue"]) if "intValue" in value else value["stringValue"]
    return attributes


def mapping_statements() -> list[str]:
    """Return only statements under the transform, bounded by root YAML keys."""
    lines = collector_config().splitlines()
    start = lines.index("  transform/openclaw_native:")
    end = lines.index("exporters:", start)
    return [line.strip().removeprefix("- ") for line in lines[start:end] if line.strip().startswith("- set(")]


def mapping_statement(target: str, source: str) -> str:
    expression = f'set(span.attributes["{target}"], span.attributes["{source}"])'
    return next(statement for statement in mapping_statements() if statement.startswith(expression))


def literal_mapping_statement(target: str, value: str) -> str:
    expression = f'set(span.attributes["{target}"], "{value}")'
    return next(statement for statement in mapping_statements() if statement.startswith(expression))


def test_native_fixture_proves_gen_ai_input_is_cache_inclusive():
    attributes = fixture_attributes()
    assert attributes["openclaw.model_call.usage.input_tokens"] + attributes[
        "gen_ai.usage.cache_read.input_tokens"
    ] + attributes["gen_ai.usage.cache_creation.input_tokens"] == attributes[
        "gen_ai.usage.input_tokens"
    ]


def test_manifest_maps_selected_native_call_without_double_counting_cache_tokens():
    prompt_tokens = mapping_statement("prov.llm.prompt_tokens", "gen_ai.usage.input_tokens")

    assert prompt_tokens.startswith('set(span.attributes["prov.llm.prompt_tokens"], span.attributes["gen_ai.usage.input_tokens"])')
    assert (
        'span.attributes["gen_ai.usage.input_tokens"] + '
        'span.attributes["gen_ai.usage.cache_read.input_tokens"]'
    ) not in prompt_tokens


def test_native_mapping_skips_malformed_sources_and_preserves_existing_targets():
    for target, value in (("prov.harness", "openclaw"), ("prov.source", "native")):
        statement = literal_mapping_statement(target, value)
        assert 'resource.attributes["service.name"] == "openclaw"' in statement
        assert 'span.name == "openclaw.model.call"' in statement
        assert f'span.attributes["{target}"] == nil' in statement

    source_targets = {
        "prov.llm.provider": ("openclaw.provider", "IsString"),
        "prov.llm.model": ("gen_ai.request.model", "IsString"),
        "prov.llm.prompt_tokens": ("gen_ai.usage.input_tokens", "IsInt"),
        "prov.llm.completion_tokens": ("gen_ai.usage.output_tokens", "IsInt"),
        "tokens.cache_read": ("gen_ai.usage.cache_read.input_tokens", "IsInt"),
        "tokens.cache_write": ("gen_ai.usage.cache_creation.input_tokens", "IsInt"),
    }
    for target, (source, type_guard) in source_targets.items():
        statement = mapping_statement(target, source)
        assert 'resource.attributes["service.name"] == "openclaw"' in statement
        assert 'span.name == "openclaw.model.call"' in statement
        assert f'span.attributes["{source}"] != nil' in statement
        assert f'{type_guard}(span.attributes["{source}"])' in statement
        assert f'span.attributes["{target}"] == nil' in statement

    fallback = mapping_statement("prov.llm.model", "openclaw.model")
    assert 'span.attributes["gen_ai.request.model"] == nil' in fallback
    assert 'span.attributes["openclaw.model"] != nil' in fallback
    assert 'IsString(span.attributes["openclaw.model"])' in fallback
    assert 'span.attributes["prov.llm.model"] == nil' in fallback

    correlation = mapping_statement("prov.session.id", "openclaw.session.correlation_id")
    assert 'resource.attributes["service.name"] == "openclaw"' in correlation
    assert 'span.name == "openclaw.model.call"' in correlation
    assert 'span.attributes["openclaw.session.correlation_id"] != nil' in correlation
    assert 'IsString(span.attributes["openclaw.session.correlation_id"])' in correlation
    assert 'span.attributes["prov.session.id"] == nil' in correlation


def test_manifest_orders_mapping_after_both_strippers_and_limits_it_to_native_model_calls():
    config = collector_config()

    assert "processors: [memory_limiter, attributes/strip_pii, attributes/strip_openclaw_content, transform/openclaw_native, batch]" in config
    statements = mapping_statements()
    mapping = "\n".join(statements)
    assert len(statements) == 10
    for statement in statements:
        assert 'resource.attributes["service.name"] == "openclaw"' in statement
        assert 'span.name == "openclaw.model.call"' in statement
    for forbidden in ("cost.usd", "prov.activity.type"):
        assert forbidden not in mapping


def test_manifest_strips_raw_openclaw_session_ids_before_native_mapping():
    config = collector_config()
    strip_start = config.index("attributes/strip_openclaw_content:")
    mapping_start = config.index("transform/openclaw_native:")
    strip_config = config[strip_start:mapping_start]

    strip_lines = strip_config.splitlines()
    for key in ("openclaw.session_id", "openclaw.sessionId", "openclaw.session_key", "openclaw.sessionKey"):
        key_index = strip_lines.index(f"      - key: {key}")
        assert strip_lines[key_index + 1].strip() == "action: delete"


@both_configs
def test_pinned_collector_accepts_extracted_configuration(manifest):
    with tempfile.TemporaryDirectory() as tempdir:
        config_path = Path(tempdir) / "collector.yaml"
        config_path.write_text(collector_config(manifest))
        Path(tempdir).chmod(0o755)
        config_path.chmod(0o644)
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "-e",
                f"LANGFUSE_OTLP_AUTH_HEADER={TEST_AUTH}",
                "-v",
                f"{tempdir}:/conf:ro",
                COLLECTOR_IMAGE,
                "validate",
                "--config=/conf/collector.yaml",
            ],
            check=True,
            timeout=30,
            capture_output=True,
            text=True,
        )


def _tempo_shape(otlp_payload: dict) -> dict:
    """Convert a captured OTLP exporter payload into Tempo's trace response shape."""
    return {
        "batches": [
            {
                "resource": resource_span["resource"],
                "scopeSpans": resource_span["scopeSpans"],
            }
            for resource_span in otlp_payload["resourceSpans"]
        ]
    }


PII = {"user.email", "user.id", "user.account_uuid", "user.account_id", "organization.id"}
NATIVE_PRIVATE = {
    "openclaw.content.input_messages",
    "openclaw.content.unanticipated_field",
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.tool.definitions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "input.value",
    "output.value",
    "openclaw.session_id",
    "openclaw.sessionId",
    "openclaw.session_key",
    "openclaw.sessionKey",
}
EXISTING_TARGETS = {
    "prov.harness": "original-harness",
    "prov.source": "original-source",
    "prov.llm.provider": "original-provider",
    "prov.llm.model": "original-model",
    "prov.session.id": "original-correlation",
    "prov.llm.prompt_tokens": 1,
    "prov.llm.completion_tokens": 2,
    "tokens.cache_read": 3,
    "tokens.cache_write": 4,
}
MALFORMED_SOURCES = {
    "openclaw.provider": 7,
    "gen_ai.request.model": 8,
    "openclaw.model": "fallback-only-when-absent",
    "openclaw.session.correlation_id": 9,
    "gen_ai.usage.input_tokens": "10",
    "gen_ai.usage.output_tokens": "11",
    "gen_ai.usage.cache_read.input_tokens": "12",
    "gen_ai.usage.cache_creation.input_tokens": "13",
}


def local_privacy_payload(probe, trace_id):
    """Augment the mapping cases locally, never in the live probe."""
    now = time.time_ns()
    payload = probe.build_payload(trace_id, now)
    native_calls = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    cached = probe._attributes(native_calls[0])
    assert cached[probe.PROBE_CASE] == "cached"
    for case, attributes in (
        ("preserve", {**cached, **EXISTING_TARGETS}),
        ("malformed", MALFORMED_SOURCES),
    ):
        native_calls.append(probe._span("openclaw.model.call", trace_id, now, {**attributes, probe.PROBE_CASE: case}))
    for batch in payload["resourceSpans"]:
        native = probe._attributes(batch["resource"])["service.name"] == "openclaw"
        keys = PII | NATIVE_PRIVATE if native else PII
        for scope in batch["scopeSpans"]:
            for span in scope["spans"]:
                missing = keys - probe._attributes(span).keys()
                span["attributes"].extend(probe.attribute(key, "synthetic-private") for key in sorted(missing))
    return payload


def assert_private_mapping(probe, trace_id, path, export):
    trace = _tempo_shape(export)
    spans = probe._trace_spans(trace)
    for case, (service, _, attributes) in spans.items():
        private = PII | NATIVE_PRIVATE if service == "openclaw" else PII
        leaked = private.intersection(attributes)
        assert not leaked, (path, case, leaked)
    assert "synthetic-private" not in json.dumps(export), path
    # Includes existing model/session targets, an OpenClaw usage span
    # and a same-name call from another service retaining its content.
    probe.assert_mapped_trace(trace, trace_id)
    assert EXISTING_TARGETS.items() <= spans["preserve"][2].items(), path
    assert spans["malformed"][2] == {
        **MALFORMED_SOURCES,
        probe.PROBE_CASE: "malformed",
        "prov.harness": "openclaw",
        "prov.source": "native",
    }, path


@both_configs
def test_pinned_collector_executes_native_mapping_locally_without_production_endpoints(manifest):
    """Exercise every configured OTLP exporter with the same privacy controls."""
    probe = mapping_probe()
    trace_id = "d" * 32
    expected = {"/v1/traces": None}
    if manifest == FANOUT:
        expected["/api/public/otel/v1/traces"] = TEST_AUTH
    received = queue.Queue()

    class CaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - HTTP handler API
            length = int(self.headers["Content-Length"])
            body = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            received.put((self.path, self.headers.get("Authorization"), json.loads(body)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A003 - stdlib callback name
            return

    capture_server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
    capture_thread = threading.Thread(target=capture_server.serve_forever, daemon=True)
    capture_thread.start()
    receiver_port = loopback_port()
    grpc_port = loopback_port()
    capture_port = capture_server.server_address[1]
    collector = None
    try:
        config = local_collector_config(manifest, receiver_port, grpc_port, capture_port)
        with tempfile.TemporaryDirectory() as tempdir:
            config_path = Path(tempdir) / "collector.yaml"
            config_path.write_text(config)
            Path(tempdir).chmod(0o755)
            config_path.chmod(0o644)
            collector = subprocess.Popen(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "host",
                    "-e",
                    f"LANGFUSE_OTLP_AUTH_HEADER={TEST_AUTH}",
                    "-e",
                    "NO_PROXY=127.0.0.1",
                    "-v",
                    f"{tempdir}:/conf:ro",
                    COLLECTOR_IMAGE,
                    "--config=/conf/collector.yaml",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            payload = json.dumps(local_privacy_payload(probe, trace_id)).encode()
            request = urllib.request.Request(
                f"http://127.0.0.1:{receiver_port}/v1/traces",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline = time.monotonic() + 20
            while True:
                try:
                    with opener.open(request, timeout=2):
                        pass
                    break
                except urllib.error.URLError:
                    if collector.poll() is not None:
                        _, stderr = collector.communicate()
                        raise AssertionError(f"local collector exited before binding: {stderr}")
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
            captured = {}
            for _ in expected:
                try:
                    path, auth, export = received.get(timeout=10)
                except queue.Empty:
                    pytest.fail(f"missing exports: {expected.keys() - captured.keys()}")
                assert auth == expected[path]
                captured[path] = export

        assert captured.keys() == expected.keys()
        for path, export in captured.items():
            assert_private_mapping(probe, trace_id, path, export)
    finally:
        if collector:
            collector.terminate()
            try:
                collector.wait(timeout=10)
            except subprocess.TimeoutExpired:
                collector.kill()
                collector.wait(timeout=10)
        capture_server.shutdown()
        capture_server.server_close()
