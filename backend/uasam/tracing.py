"""W3C trace context helpers for agent session creation."""
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_propagator = TraceContextTextMapPropagator()
_tracer = trace.get_tracer("otas.uasam")


def current_traceparent() -> str | None:
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if not ctx or not ctx.is_valid:
        return None
    return f"00-{format(ctx.trace_id, '032x')}-{format(ctx.span_id, '016x')}-01"


@contextmanager
def session_span(request, name: str, attributes: dict):
    carrier = {}
    traceparent = request.headers.get("traceparent")
    if traceparent:
        carrier["traceparent"] = traceparent
    parent = _propagator.extract(carrier)
    with _tracer.start_as_current_span(name, context=parent, kind=SpanKind.SERVER) as span:
        for key, value in attributes.items():
            if value is not None:
                span.set_attribute(key, str(value))
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise
