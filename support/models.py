"""Gemini and offline adapters that accept only the prepared model context."""

import os
import re
from uuid import uuid4

import httpx
from google.genai.errors import APIError
from google.genai.types import CountTokensConfig, HttpOptions, HttpRetryOptions
from langchain_core.messages import AIMessage

from .context import RoleContext
from .knowledge_answers import KB_TOOL, RETURN_SEARCH, PolicyDraft, offline_policy_query
from .provider_usage import chat_counts, observe_call
from .run_errors import RetryableProviderError
from .schemas import Review, Routing

PROVIDER_TIMEOUT_SECONDS = 15


def invoke_provider(runnable, context: RoleContext):
    """Map transient provider failures to codes the durable worker can retry."""
    try:
        return runnable.invoke(context.messages, max_output_tokens=context.budget.output_tokens)
    except (TimeoutError, httpx.TimeoutException) as error:
        raise RetryableProviderError('provider_timeout') from error
    except httpx.TransportError as error:
        raise RetryableProviderError('provider_unavailable') from error
    except Exception as error:
        # The LangChain adapter wraps client errors and preserves the SDK exception as its cause.
        original = error if isinstance(error, APIError) else error.__cause__
        if not isinstance(original, APIError):
            raise
        if original.code == 429:
            raise RetryableProviderError('provider_throttled') from error
        if original.code in {408, 504}:
            raise RetryableProviderError('provider_timeout') from error
        if original.code in {500, 502, 503}:
            raise RetryableProviderError('provider_unavailable') from error
        raise


class GeminiBackend:
    """Send budgeted prompts to Gemini through the LangChain adapter."""

    def __init__(self, observer=None):
        """Defer provider setup until a live model call needs it."""
        self._model = None
        self.observer = observer

    @property
    def model(self):
        """Load the configured Gemini model without putting credentials in state."""
        if self._model is None:
            from langchain_google_genai import ChatGoogleGenerativeAI
            key = os.getenv('GEMINI_API_KEY')
            model_id = os.getenv('GEMINI_MODEL')
            if not key or not model_id:
                raise ValueError('Set GEMINI_API_KEY and GEMINI_MODEL in .env before using Gemini mode.')
            self._model = ChatGoogleGenerativeAI(model=model_id, api_key=key, vertexai=False,
                temperature=0, timeout=PROVIDER_TIMEOUT_SECONDS, max_retries=1)
        return self._model

    def count_context_tokens(self, text: str) -> int | None:
        """Try Gemini's tokenizer for serialized text and fall back on failure."""
        try:
            model = self.model
            result = observe_call(
                self.observer, 'count_tokens', model.model,
                lambda: model.client.models.count_tokens(model=model.model, contents=text,
                    config=CountTokensConfig(http_options=HttpOptions(
                    timeout=PROVIDER_TIMEOUT_SECONDS * 1000, retry_options=HttpRetryOptions(attempts=1),
                    ))),
                lambda response: {'counted_tokens': response.total_tokens},
            )
            return result.total_tokens
        except Exception:
            # Counting is supplementary. Generation still uses an enforced estimated budget.
            return None

    def triage(self, context: RoleContext) -> Routing:
        """Classify the request with a structured, output-limited response."""
        return self.structured(Routing, context)

    def specialist(self, context: RoleContext) -> AIMessage:
        """Bind only the route's tools and apply the specialist output limit."""
        return self.called(self.model.bind_tools(context.tools), context)

    def review(self, context: RoleContext) -> Review:
        """Ask for a structured verdict on the prepared draft and evidence."""
        return self.structured(Review, context)

    def called(self, runnable, context: RoleContext):
        """Measure one chat request at the provider boundary."""
        return observe_call(self.observer, context.role, getattr(self.model, 'model', 'gemini'),
                            lambda: invoke_provider(runnable, context), chat_counts)

    def structured(self, schema, context: RoleContext):
        """Keep validated output and count the raw provider metadata separately."""
        result = self.called(self.model.with_structured_output(schema, method='json_schema', include_raw=True), context)
        if result['parsing_error']:
            raise result['parsing_error']
        return schema.model_validate(result['parsed'])


class DemoBackend:
    """Exercise the real workflow with scripted responses and local token estimates."""

    def triage(self, context: RoleContext) -> Routing:
        """Use simple keywords as a reproducible offline routing baseline."""
        request = context.data['request']
        has_order = re.search(r'\bORD-[0-9]+\b', request, re.I)
        if not has_order and re.search(
            r'\b(warranty|shipping|policy|return window|guest checkout|contact support|priority service|injection fixture)\b',
            request, re.I,
        ):
            intent = 'policy'
        elif re.search(r'\b(return|refund)\b', request, re.I):
            intent = 'return'
        elif re.search(r'order|track|delivery|ORD-', request, re.I):
            intent = 'tracking'
        else:
            intent = 'general'
        return Routing(intent=intent, reason='Offline keyword classification.')

    def specialist(self, context: RoleContext) -> AIMessage:
        """Run scripted tool selection and produce an evidence-backed demo draft."""
        data = context.data
        order_id = data['order_id']
        if not data['evidence']:
            query = RETURN_SEARCH if data['intent'] == 'return' else offline_policy_query(data['request'])
            args = {'get_return_policy': {}, KB_TOOL: {'query': query or 'policy'}}
            return AIMessage(content='', tool_calls=[
                {'name': tool.name, 'args': args.get(tool.name, {'order_id': order_id}),
                 'id': str(uuid4()), 'type': 'tool_call'}
                for tool in context.tools
            ])
        results = {entry['tool']: entry['result'] for entry in data['evidence']}
        if data['intent'] == 'policy':
            passage = next((item for item in results[KB_TOOL]['passages'] if item['answerable']), None)
            return AIMessage(content=(PolicyDraft(quote=passage['text'], citation=passage['citation']).model_dump_json()
                                      if passage else '{}'))
        primary = 'get_shipping_status' if data['intent'] == 'tracking' else 'get_order'
        order = results.get(primary, {})
        if 'error' in order:
            return AIMessage(content='That order is unavailable for this customer. Please check the ID.')
        if data['intent'] == 'tracking':
            return AIMessage(content=f"{order_id} ({order['item']}) has status: {order['status']}.")
        eligible = results['check_return_eligibility']['eligible']
        window = results['get_return_policy']['return_window_days']
        answer = (f'{order_id} is eligible to request a return. Human approval is required.' if eligible else
                  f'{order_id} is not eligible: the item must be delivered, unopened, and within {window} days of delivery.')
        return AIMessage(content=answer + ' No refund has been executed.')

    def review(self, context: RoleContext) -> Review:
        """Return a labeled offline verdict after the graph's deterministic checks."""
        return Review(approved=True, reason='Offline scripted verdict.')
