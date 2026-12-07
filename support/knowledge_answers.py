"""Define the curated FAQ keys and verify answers against complete passages."""

import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError

FAQ_QUERIES = {
    'how long does standard shipping take?': 'standard shipping',
    'what is the warranty period?': 'warranty period',
    'how do i contact support?': 'contact support',
}
RETURN_SEARCH = 'delivered unopened items qualify return human approval'
KB_TOOL = 'search_knowledge_base'


class PolicyDraft(BaseModel):
    """Require a verbatim excerpt and a single citation from the case evidence."""

    model_config = ConfigDict(extra='forbid', strict=True)
    quote: str = Field(min_length=1, max_length=650)
    citation: str = Field(pattern=r'^KB-[1-9][0-9]{0,17}$')


class SearchPassage(BaseModel):
    """Keep only the documented fields of a search passage at the tool boundary."""

    model_config = ConfigDict(extra='forbid', strict=True)
    text: str = Field(min_length=1, max_length=620)
    citation: str = Field(pattern=r'^KB-[1-9][0-9]{0,17}$')
    document_id: str = Field(max_length=40)
    topic: str = Field(max_length=16)
    title: str = Field(max_length=80)
    version: int = Field(gt=0)
    location: str = Field(max_length=120)
    url: str | None = Field(max_length=180)
    rule_version: str | None = Field(max_length=40)
    public: bool
    answerable: bool
    score: int | float = Field(ge=0)
    kind: str = Field(default='text', max_length=16)
    confidence: float | None = Field(default=None, ge=0, le=100)


class RetrievalInfo(BaseModel):
    """Bound the strategy and vector-coverage diagnostics sent with evidence."""

    model_config = ConfigDict(extra='forbid', strict=True)
    requested: str = Field(pattern=r'^(dense|hybrid)$')
    method: str = Field(pattern=r'^(lexical|dense|hybrid)$')
    status: str = Field(max_length=32)
    indexed: int = Field(ge=0)
    eligible: int = Field(ge=0)


class SearchResult(BaseModel):
    """Validate the retrieval envelope before exposing it to a model."""

    model_config = ConfigDict(extra='forbid', strict=True)
    generation: int = Field(ge=0)
    valid_until: int | None
    overflow: bool
    passages: list[SearchPassage] = Field(max_length=2)
    retrieval: RetrievalInfo | None = None


def faq_query(question: str) -> str:
    """Normalize case and spacing while preserving words and punctuation."""
    return ' '.join(question.lower().split())


def offline_policy_query(question: str) -> str:
    """Use curated terms for known FAQs and remove common question words otherwise."""
    if curated := FAQ_QUERIES.get(faq_query(question)):
        return curated
    stop = {'a', 'an', 'are', 'can', 'do', 'does', 'for', 'how', 'i', 'is', 'it', 'long',
            'me', 'of', 'on', 's', 'the', 'to', 'what', 'when', 'where', 'with', 'you', 'your'}
    words = re.findall(r'[^\W_]+', question.lower())
    terms = [word for word in words if word not in stop][:12]
    return ' '.join(terms)[:240]


def check_policy_draft(draft: str, result: dict) -> dict | None:
    """Accept only an entire, eligible passage cited from this search result."""
    try:
        selected = PolicyDraft.model_validate_json(draft)
    except ValidationError:
        return None
    return next((passage for passage in result.get('passages', [])
                 if passage['citation'] == selected.citation and passage['text'] == selected.quote
                 and passage['answerable']), None)


def render_policy_answer(passage: dict) -> str:
    """Render a verified quote and its source without free-form model prose."""
    return (f"{passage['text']}\n\n"
            f"[{passage['citation']}] {passage['title']} · version {passage['version']} · {passage['location']}")
