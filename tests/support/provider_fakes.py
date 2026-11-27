import json
from types import SimpleNamespace


from github_ai_review.persistence import request_digest
from github_ai_review.side_effects import ProviderCapabilities, ProviderOutcome
from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks


BUSINESS_FIELDS = {
    "repository": "org/repo",
    "pr_number": 12,
    "revision": "abc",
    "chunk": 3,
}


class RawResponses:
    """Expose SDK raw status/headers while retaining existing response doubles."""
    def __init__(self, delegate):
        self.delegate = delegate

    @staticmethod
    def wrap(response):
        return SimpleNamespace(status_code=200,
            headers={"x-request-id": getattr(response, "_request_id", "test-request")},
            parse=lambda: response)

    def create(self, **kwargs):
        return self.wrap(self.delegate.create(**kwargs))

    def retrieve(self, response_id):
        return self.wrap(self.delegate.retrieve(response_id))

def reserve(ledger, **overrides):
    body = {"review": BUSINESS_FIELDS, "instructions": "frozen"}
    arguments = dict(
        provider="fake",
        operation="review",
        operation_key="node-invocation-1",
        idempotency_key="provider-idem-1",
        reference_key="client-ref-1",
        business_key=json.dumps(BUSINESS_FIELDS),
        business_fields=BUSINESS_FIELDS,
        frozen_request=body,
        request_digest_value=request_digest(body),
        thread_id="thread",
        run_id="run",
        task_id="chunk-3",
    )
    arguments.update(overrides)
    return ledger.reserve(**arguments)


def sent_request(ledger, response_id=None):
    request = reserve(ledger)
    attempt = ledger.begin_attempt(
        request.effect_id, run_id="before-crash", task_id="chunk-3"
    )
    request = ledger.prepare_dispatch(request.effect_id, attempt)
    if response_id:
        ledger.mark_provider_accepted(
            request.effect_id,
            provider_response_id=response_id,
            provider_request_id="debug-id",
        )
    return request


class FakeProvider:
    def __init__(self, capabilities=ProviderCapabilities(), **outcomes):
        self.capabilities = capabilities
        self.outcomes = outcomes
        self.calls = []

    def _call(self, method, request):
        self.calls.append((method, request))
        value = self.outcomes.get(method, ProviderOutcome("unsupported"))
        if isinstance(value, list):
            value = value.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def execute(self, request, diagnostic_id, accepted):
        outcome = self._call("execute", request)
        accepted(outcome.provider_response_id, outcome.provider_request_id)
        return outcome

    def replay_idempotency(self, request, diagnostic_id, accepted):
        return self._call("idempotency", request)

    def lookup_reference(self, request):
        return self._call("reference", request)

    def lookup_business(self, request):
        return self._call("business", request)

    def retrieve(self, request):
        return self._call("resource", request)


def controlled(fn, retries=1, extra_tasks=None):
    return run_thread_pool_tasks(
        tasks=[ThreadPoolTask("recover", fn), *(extra_tasks or [])],
        task_group="chunk_review",
        max_workers=2,
        max_retries=retries,
        max_failed_tasks=0,
        retry_base_seconds=0,
    )
