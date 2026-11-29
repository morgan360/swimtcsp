"""Shared OpenAI plumbing for both chatbots: model choice, safe calls.

Every model and embedding call in the project goes through here so that the two
bots, the management commands and the admin action cannot drift apart on model
choice — which is exactly what happened before, with three settings files
declaring different defaults and views.py preferring os.getenv() over any of
them.
"""
import logging

from django.conf import settings
from openai import OpenAI

from chatbot.helpers import budget
from chatbot.helpers import CONTACT_RECEPTION

logger = logging.getLogger(__name__)

_client = None

# Models that take the older completion parameters. Newer models reject
# max_tokens (they want max_completion_tokens) and reject any temperature other
# than the default, so the call has to be shaped per model.
LEGACY_PARAM_MODELS = {"gpt-4o", "gpt-4o-mini", "gpt-4", "gpt-4-turbo"}

FRIENDLY_ERROR = (
    f"Sorry — I can't answer right now. Please try again in a few minutes, or "
    f"{CONTACT_RECEPTION} if it's urgent."
)


def get_client():
    """The shared OpenAI client, built on first use.

    Lazy so that importing this module doesn't reach into Django settings
    before they're configured, and so a missing key fails at call time with a
    handled error rather than at import time with a 500 on every page.
    """
    global _client
    if _client is None:
        _client = OpenAI(api_key=settings.OPENAI_API_KEY)
    return _client


def chat_model():
    """The configured chat model (OPENAI_CHAT_MODEL in .env)."""
    return getattr(settings, "OPENAI_CHAT_MODEL", "gpt-5.4-mini")


def embed_model():
    """The configured embedding model (OPENAI_EMBED_MODEL in .env).

    Must stay in step with the model used to build FAQEntry.embedding — mixing
    the two produces plausible-looking similarity scores against vectors from a
    different space, which degrades matching without ever raising.
    """
    return getattr(settings, "OPENAI_EMBED_MODEL", "text-embedding-3-small")


def ask_openai(messages, *, max_tokens=600, temperature=0.3, timeout=20):
    """Call the chat model, returning (answer, error_message).

    Never raises: a provider outage, an expired key or an exhausted balance
    should show a customer a friendly note, not a 500 page or a raw traceback.

    The site-wide budget is enforced here rather than in the views because this
    is the one place every *customer-facing* model call passes through — the
    same reason model choice lives here. A check in the two views would be two
    checks to keep in step, and the drift would be invisible until the bill
    arrived. The moderation screen deliberately does not come through here; see
    raw_completion.
    """
    if not budget.consume_model_call():
        return None, budget.BUDGET_SPENT

    try:
        return raw_completion(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
        ), None
    except Exception as exc:
        logger.exception("Chat completion failed: %s", exc)
        return None, FRIENDLY_ERROR


def raw_completion(messages, *, model=None, max_tokens=600, temperature=0.3, timeout=20):
    """A completion with no budget accounting. Raises, unlike ask_openai.

    Separate from ask_openai so the moderation screen cannot be switched off by
    a spent budget: an abuser who exhausted the ceiling on purpose would
    otherwise walk through the check unscreened for the rest of the window.
    Screening is bounded by the throttle instead, which caps how many messages
    any one caller can send at all.

    Everything that shapes a call still lives here, so the two callers cannot
    drift apart on model choice or on parameter shape.
    """
    model = model or chat_model()
    kwargs = {"model": model, "messages": messages, "timeout": timeout}

    if model in LEGACY_PARAM_MODELS:
        kwargs["max_tokens"] = max_tokens
        kwargs["temperature"] = temperature
    else:
        kwargs["max_completion_tokens"] = max_tokens

    response = get_client().chat.completions.create(**kwargs)
    return response.choices[0].message.content


def embed(text, *, timeout=15):
    """Embed a single string, or return None if the API is unavailable.

    Callers degrade to an unmatched query rather than failing the request.
    """
    try:
        response = get_client().embeddings.create(
            model=embed_model(),
            input=text,
            timeout=timeout,
        )
        return response.data[0].embedding
    except Exception as exc:
        logger.exception("Embedding failed: %s", exc)
        return None
