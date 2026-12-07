import logging

import pytest
import sentry_sdk
import sentry_sdk.transport
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from edutap.observability_settings import (
    ObservabilitySettings,
    install_observability,
    logfire_options,
    sentry_options,
)


def test_traces_do_not_travel_both_paths():
    # Traces go to the OTLP collector. Sentry's own tracing would be a second copy of
    # the same spans in a second system, and Bugsink -- the tracker this estate runs
    # -- states that it intentionally does not support them.
    #
    # None, not 0: a rate of 0 still starts a transaction per request, discards it,
    # and reports the discard in a client report -- an envelope a minute per process.
    assert sentry_options(ObservabilitySettings())["traces_sample_rate"] is None


def test_no_session_statistics_leave_the_process():
    # Release health is on by default and aggregates every request, health checks
    # included, into a sessions envelope flushed once a minute per process. The
    # tracker this estate runs does not use it; measured on 2026-10-12, it was 86 % of
    # all requests on the vhost the tracker sits behind.
    assert sentry_options(ObservabilitySettings())["auto_session_tracking"] is False


def test_nothing_that_carries_a_person_is_switched_on():
    # Each of these was chosen against a measurement in the data provider's
    # observability design record, and each contradicts the backend's own default.
    options = sentry_options(ObservabilitySettings())
    # sentry-sdk 3 collects every category the option leaves out, so each one is
    # named and switched off. With frame variables on, an Authorization header sits in
    # the ASGI scope, which is a local in most frames of an ASGI stack, and the bearer
    # token then appears dozens of times in an event whose rendered header reads
    # [Filtered].
    assert options["data_collection"] == {
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_headers": {"request": {"mode": "off"}},
        "http_bodies": [],
        "url_query_params": {"mode": "off"},
        "graphql": {"document": False, "variables": False},
        "gen_ai": {"inputs": False, "outputs": False},
        "mcp": {"inputs": False, "outputs": False},
        "database_query_data": False,
        "queues": False,
        "stack_frame_variables": False,
    }
    # For a service whose request body *is* the identifying datum there is no partial
    # version of this.
    assert options["max_request_body_size"] == "never"
    # Sentry's LoggingIntegration is on by default and turns every WARNING/ERROR
    # record into a breadcrumb carrying the formatted message verbatim, on a path
    # none of the other options constrains.
    assert options["max_breadcrumbs"] == 0


def test_a_category_the_sdk_adds_later_does_not_go_unnoticed():
    # An omitted category is collected. If a future sentry-sdk adds one, the mapping
    # above silently stops covering everything -- so the set of categories is compared
    # with the SDK's own resolution of an empty option. `_resolve` is private; reading
    # it here is the price of a test that fails on the release that adds a category
    # rather than on the incident that finds it. `frame_context_lines` is the one left
    # at its default on purpose: source lines are code, not data.
    from sentry_sdk.data_collection import _resolve

    from edutap.observability_settings.install import DATA_COLLECTION

    assert set(DATA_COLLECTION) == set(_resolve({})) - {"frame_context_lines"}


def test_each_call_gets_its_own_mapping():
    # The mapping goes into a third-party client. Handing out the module constant
    # would let a mutation there change the options of the next client in the process.
    first = sentry_options(ObservabilitySettings())
    first["data_collection"]["user_info"] = True
    assert sentry_options(ObservabilitySettings())["data_collection"]["user_info"] is False


def test_the_environment_labels_every_event():
    options = sentry_options(ObservabilitySettings(environment="staging"))
    assert options["environment"] == "staging"


def test_logfire_never_sends_to_the_hosted_backend():
    # This estate runs its own collector. logfire defaults send_to_logfire to True,
    # so leaving it unset would ship spans to a third party on the first deploy that
    # happened to carry a token.
    options = logfire_options(ObservabilitySettings(), service_name="worker")
    assert options["send_to_logfire"] is False
    assert options["service_name"] == "worker"


def test_the_console_stands_in_until_a_collector_exists(monkeypatch):
    # Measured against logfire 4.40: with send_to_logfire=False and no
    # OTEL_EXPORTER_OTLP_ENDPOINT, no exporter is installed at all. Without the
    # console, an instrumented service would then be indistinguishable from an
    # uninstrumented one -- which is how instrumentation reaches production broken.
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert logfire_options(ObservabilitySettings(), service_name="worker")["console"] is not False


def test_the_console_stands_down_once_the_collector_is_there(monkeypatch):
    # Printing every span into the container log is a development aid, not a
    # production one.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    assert logfire_options(ObservabilitySettings(), service_name="worker")["console"] is False


def test_installing_with_telemetry_off_touches_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "edutap.observability_settings.install.logfire.configure",
        lambda **kwargs: calls.append(kwargs),
    )
    settings = ObservabilitySettings(telemetry_enabled=False)
    install_observability(settings, service_name="worker")
    assert calls == []


def test_installing_without_a_dsn_does_not_start_the_error_tracker(monkeypatch):
    monkeypatch.setattr(
        "edutap.observability_settings.install.logfire.configure", lambda **kwargs: None
    )
    calls = []
    monkeypatch.setattr(
        "edutap.observability_settings.install.sentry_sdk.init",
        lambda **kwargs: calls.append(kwargs),
    )
    install_observability(ObservabilitySettings(), service_name="worker")
    assert calls == []


def test_installing_with_a_dsn_starts_it_with_the_measured_options(monkeypatch):
    monkeypatch.setattr(
        "edutap.observability_settings.install.logfire.configure", lambda **kwargs: None
    )
    calls = []
    monkeypatch.setattr(
        "edutap.observability_settings.install.sentry_sdk.init",
        lambda **kwargs: calls.append(kwargs),
    )
    settings = ObservabilitySettings(sentry_dsn=SecretStr("https://key@example.invalid/1"))
    install_observability(settings, service_name="worker")
    assert len(calls) == 1
    assert calls[0]["dsn"] == "https://key@example.invalid/1"
    assert calls[0]["max_breadcrumbs"] == 0


def test_a_real_install_renders_a_findable_line(capsys, monkeypatch):
    # The one test with nothing mocked. Everything above asserts what would be passed
    # to the backends; this asserts that passing it actually works -- a wrong
    # processor order or a level name the filter does not know shows up here and
    # nowhere else.
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    install_observability(ObservabilitySettings(), service_name="probe")

    structlog.get_logger().warning("moved to dlq", topic="pass.state", offset=17)

    rendered = capsys.readouterr().out
    assert '"event": "moved to dlq"' in rendered
    assert '"topic": "pass.state"' in rendered
    assert '"offset": 17' in rendered
    # Structured, not formatted: the fields have to survive as fields, or a DLQ entry
    # cannot be found again by the value that identifies it.
    assert '"level": "warning"' in rendered


def test_the_level_actually_filters(capsys, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    install_observability(ObservabilitySettings(log_level="ERROR"), service_name="probe")

    structlog.get_logger().info("routine")

    assert "routine" not in capsys.readouterr().out


def test_the_release_says_which_artefact_is_running():
    """Without it, no issue can ever be marked fixed.

    Measured on the LMU Bugsink instance on 2026-08-28: 7260 events, every single one
    with an empty release. "Resolved in the next release" is built on this field, so
    the workflow was not merely inconvenient -- it was unavailable.
    """
    options = sentry_options(
        ObservabilitySettings(release="2026-08-28_1859"), service_version="1.0.0.dev0"
    )
    assert options["release"] == "2026-08-28_1859"


def test_the_package_version_is_the_fallback_not_the_answer():
    """A deployment names its artefact; the distribution version is what is left.

    For a service `importlib.metadata.version()` is typically a placeholder like
    `1.0.0.dev0` that stays the same across a hundred deployments -- better than
    nothing, and honest about what it is.
    """
    options = sentry_options(ObservabilitySettings(), service_version="1.0.0.dev0")
    assert options["release"] == "1.0.0.dev0"

    ohne = sentry_options(ObservabilitySettings())
    assert ohne["release"] is None


def test_transport_chatter_is_not_a_defect():
    """The Kafka clients log ERROR for every failed connection attempt, and recover.

    Measured on the same instance: of 7260 events, 1197 were retry chatter from three
    services during a rolling update in which nothing was actually wrong.
    """
    from edutap.observability_settings.install import NOISY_LOGGERS

    assert "aiokafka" in NOISY_LOGGERS
    assert "kafka" in NOISY_LOGGERS


class _CapturingTransport(sentry_sdk.transport.Transport):
    """Keeps every envelope instead of sending it."""

    def __init__(self, options=None):
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)


@pytest.fixture
def tracker():
    """A real Sentry client with the package's options, on a transport we can read."""
    transport = _CapturingTransport()
    sentry_sdk.init(
        dsn="https://key@example.invalid/1",
        transport=transport,
        **sentry_options(ObservabilitySettings()),
    )
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.init()


def test_a_process_that_only_answers_health_checks_sends_the_tracker_nothing(tracker):
    """Nothing but defects goes to the tracker -- measured, not inferred from options.

    Measured on 2026-10-12 with sentry-sdk 2.69.2 and 2.71.0 against the 0.2.0 options:
    a FastAPI process receiving nothing but its health check sent one envelope a
    minute, carrying `sessions` and a `client_report` of discarded transactions. Two
    services, three and eight processes, made that 86 % of all requests on the vhost
    in front of the tracker -- traffic around the clock that the tracker discards.
    """
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    with TestClient(app) as client:
        for _ in range(4):
            client.get("/health")
    sentry_sdk.flush()

    assert [item.type for envelope in tracker.envelopes for item in envelope.items] == []


def test_a_defect_still_reaches_the_tracker(tracker):
    try:
        1 / 0  # noqa: B018
    except ZeroDivisionError:
        sentry_sdk.capture_exception()
    sentry_sdk.flush()

    types = [item.type for envelope in tracker.envelopes for item in envelope.items]
    assert types == ["event"]


@pytest.fixture
def installed_tracker(monkeypatch):
    """The package's own install path, with only the transport swapped for a reader.

    ``tracker`` above starts a client from ``sentry_options``; this one goes through
    ``install_observability``, so whatever it does after ``sentry_sdk.init`` -- the
    noisy loggers -- is part of what is measured.
    """
    transport = _CapturingTransport()
    real_init = sentry_sdk.init
    monkeypatch.setattr(
        "edutap.observability_settings.install.sentry_sdk.init",
        lambda **kwargs: real_init(transport=transport, **kwargs),
    )
    install_observability(
        ObservabilitySettings(
            sentry_dsn=SecretStr("https://key@example.invalid/1"), telemetry_enabled=False
        ),
        service_name="probe",
    )
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.init()


def _marker(name: str) -> str:
    """A marker that never appears literally in this file.

    Events carry five source lines around each frame. A marker written out in the test
    would be found in that context and prove nothing about the data.
    """
    return "MAR" + "KER_" + name


def _items(transport):
    return [item for envelope in transport.envelopes for item in envelope.items]


def test_a_failing_request_leaves_nothing_but_its_path(installed_tracker):
    """Measured on 2026-12-07 with sentry-sdk 3.0.2.

    Without `data_collection` the same request put every marker into the event, most
    of them into the frame variables of some twenty ASGI frames; the 0.2.x options on
    sentry-sdk 2.77.0 still sent query string and headers. The path is the one
    category Sentry does not offer to switch off, and it left under 2.x as well.
    """
    app = FastAPI()

    @app.post("/persons/{person}/fail")
    async def fail(person: str, request: Request):
        body = await request.json()
        who = _marker("LOCAL")  # noqa: F841
        raise RuntimeError(f"failed with {len(body)} fields")

    TestClient(app, raise_server_exceptions=False).post(
        f"/persons/{_marker('PATH')}/fail?person={_marker('QUERY')}",
        headers={"X-Person": _marker("HEADER"), "Cookie": "c=" + _marker("COOKIE")},
        json={"p": _marker("BODY")},
    )
    sentry_sdk.flush()

    items = _items(installed_tracker)
    assert [item.type for item in items] == ["event"], "no event, so nothing was measured"
    payload = items[0].payload.get_bytes().decode()
    leaked = [
        name
        for name in ("QUERY", "HEADER", "COOKIE", "BODY", "LOCAL", "testclient")
        if (_marker(name) if name.isupper() else name) in payload
    ]
    assert leaked == []
    assert _marker("PATH") in payload, "the path is expected; without it the probe is broken"


def test_an_error_that_is_only_logged_still_reaches_the_tracker(installed_tracker):
    # sentry-sdk 3 stopped turning ERROR records into events by default. A failure a
    # service only logs would otherwise disappear from the tracker with nothing red.
    logger = logging.getLogger("probe.service")
    logger.setLevel(logging.DEBUG)
    logger.info(_marker("INFO"))
    logger.warning(_marker("WARNING"))
    logger.error(_marker("ERROR"))
    sentry_sdk.flush()

    items = _items(installed_tracker)
    # One event and nothing else: no `log` items from Sentry's structured-log channel,
    # and the INFO and WARNING records travel neither as events nor as breadcrumbs.
    assert [item.type for item in items] == ["event"]
    payload = items[0].payload.get_bytes().decode()
    assert _marker("ERROR") in payload
    assert _marker("INFO") not in payload
    assert _marker("WARNING") not in payload


def test_transport_chatter_stays_out_of_the_tracker_on_sentry_sdk_3(installed_tracker):
    # `ignore_logger` still exists in sentry-sdk 3 and now covers only structured
    # logs. Called with the old name, these records would come back as events.
    for name in ("aiokafka", "aiokafka.conn", "kafka"):
        noisy = logging.getLogger(name)
        noisy.setLevel(logging.DEBUG)
        noisy.error("Unable to connect to node with id 1")
    sentry_sdk.flush()

    assert _items(installed_tracker) == []
