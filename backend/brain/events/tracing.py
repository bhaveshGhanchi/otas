"""W3C trace context helpers for agent event ingest."""
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_propagator = TraceContextTextMapPropagator()
_tracer = trace.get_tracer("otas.brain")


def _carrier_from_request(request) -> dict:
    headers = {}
    traceparent = request.headers.get("traceparent")
    if traceparent:
        headers["traceparent"] = traceparent
    tracestate = request.headers.get("tracestate")
    if tracestate:
        headers["tracestate"] = tracestate
    return headers


def current_trace_ids():
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if not ctx or not ctx.is_valid:
        return None, None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


@contextmanager
def ingest_span(request, name: str, attributes: dict):
    parent = _propagator.extract(_carrier_from_request(request))
    with _tracer.start_as_current_span(name, context=parent, kind=SpanKind.SERVER) as span:
        for key, value in attributes.items():
            if value is not None:
                span.set_attribute(key, value)
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise
