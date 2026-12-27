# todo: this is probably an rws-common thing if more apps need sample rate aware instrumentation
import os

import logging

import requests
from flask import has_request_context, request
from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.jinja2 import Jinja2Instrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.propagators.textmap import TextMapPropagator, default_getter, default_setter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, Sampler, SamplingResult, TraceIdRatioBased
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

logging.getLogger("opentelemetry").setLevel(logging.DEBUG)

_ch = logging.StreamHandler()
_ch.setLevel(logging.DEBUG)
_ch.setFormatter(logging.Formatter("[%(asctime)s] %(name)s: %(levelname)s: %(message)s"))
logging.getLogger().addHandler(_ch)

logging.getLogger("opentelemetry.wtf").info("tracing.py loading")

def sample_rate(endpoint):
    if endpoint == 'heartbeat':
        return 100
    if endpoint == 'api.me':
        return 10
    if endpoint and endpoint.startswith('billing.'):
        return 1
    return 2


class EndpointSampler(Sampler):
    """Keeps 1 in sample_rate(endpoint) traces."""

    def __init__(self):
        self._by_rate = {}

    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
        rate = sample_rate(request.endpoint if has_request_context() else None)
        sampler = self._by_rate.setdefault(rate, TraceIdRatioBased(1 / rate))
        result = sampler.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)
        if not result.decision.is_sampled():
            return result
        return SamplingResult(result.decision, {**(attributes or {}), 'SampleRate': rate}, result.trace_state)

    def get_description(self):
        return 'EndpointSampler'


class InheritSampleRate(SpanProcessor):
    """Copies SampleRate onto child spans (SQL, templates)"""

    def on_start(self, span, parent_context=None):
        parent_attributes = getattr(trace.get_current_span(parent_context), 'attributes', None) or {}
        if 'SampleRate' in parent_attributes:
            span.set_attribute('SampleRate', parent_attributes['SampleRate'])


def _log_export_response(response, *args, **kwargs):
    try:
        partial = ExportTraceServiceResponse.FromString(response.content).partial_success if response.ok else None
    except Exception:
        partial = None
    logging.getLogger("opentelemetry.export").info(
        "%s -> %s rejected=%s error=%r body=%r", response.url, response.status_code,
        partial.rejected_spans if partial else None, partial.error_message if partial else None,
        response.content[:500])


def _export_session():
    session = requests.Session()
    session.hooks["response"].append(_log_export_response)
    return session


class BeelinePropagator(TextMapPropagator):
    # FIXME: this should go away once everything is using otel, but for now we need to support the old beeline header for beeline apps
    #        technically we should not do this, honeycomb says to go configure your apps to use traceparent headers (what otel supports) instead
    #        however, if we're touching literally every other app, we may as well migrate them to otel
    #        also this is really easy

    # format stolen from https://github.com/honeycombio/beeline-python/blob/1e461df45a3fd9dbf285db3f243f23250fe7cf38/beeline/propagation/__init__.py
    HEADER = 'x-honeycomb-trace'

    def extract(self, carrier, context=None, getter=default_getter):
        header = getter.get(carrier, self.HEADER)
        if not header or trace.get_current_span(context).get_span_context().is_valid:
            return context
        try:
            version, data = header[0].split(';', 1)
            if version != '1':
                return context
            fields = dict(pair.split('=', 1) for pair in data.split(','))
            span_context = SpanContext(int(fields['trace_id'], 16), int(fields['parent_id'], 16),
                                       is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
        except (KeyError, ValueError):
            return context
        if not span_context.is_valid:
            return context
        return trace.set_span_in_context(NonRecordingSpan(span_context), context)

    def inject(self, carrier, context=None, setter=default_setter):
        pass

    @property
    def fields(self):
        return set()


def init_app(app):
    logging.getLogger("opentelemetry.wtf").info("tracing.py init_app")

    if 'OTEL_TRACES_SAMPLER' in os.environ:
        sampler = None
    else:
        endpoint_sampler = EndpointSampler()
        sampler = ParentBased(root=endpoint_sampler, remote_parent_sampled=endpoint_sampler,
                              remote_parent_not_sampled=endpoint_sampler)
    provider = TracerProvider(
        resource=Resource.create({} if 'OTEL_SERVICE_NAME' in os.environ else {'service.name': 'auth'}),
        sampler=sampler,
    )
    provider.add_span_processor(InheritSampleRate())

    if os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') or os.environ.get('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'):
        logging.getLogger("opentelemetry.wtf").info("tracing.py did load span processor")
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(session=_export_session())))
    trace.set_tracer_provider(provider)
    propagate.set_global_textmap(CompositePropagator([propagate.get_global_textmap(), BeelinePropagator()]))

    FlaskInstrumentor().instrument_app(app)
    SQLAlchemyInstrumentor().instrument()
    Jinja2Instrumentor().instrument()
    
    logging.getLogger("opentelemetry.wtf").info("tracing.py did finish instrumenting")

