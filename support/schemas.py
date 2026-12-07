"""State is graph memory. Pydantic models validate model and human outputs."""
import operator
from typing import Annotated, Literal, TypedDict
from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, ConfigDict, Field, StrictBool

WORKFLOW_VERSION = 4

class Routing(BaseModel):
    """Validate the model's proposed intent before the graph uses it."""

    model_config = ConfigDict(extra='forbid')
    intent: Literal['tracking', 'return', 'policy', 'general']
    reason: str = Field(min_length=1, max_length=500)

class Review(BaseModel):
    """Validate a reviewer verdict separately from evidence checks."""

    model_config = ConfigDict(extra='forbid')
    approved: StrictBool
    reason: str = Field(min_length=1, max_length=1000)

class HumanDecision(BaseModel):
    """Accept a supervisor's decision and optional short note."""

    model_config = ConfigDict(extra='forbid')
    approved: StrictBool
    note: str = Field(default='', max_length=500)
    proposal_id: str = Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
    proposal_digest: str = Field(pattern=r'^[0-9a-f]{64}$')

class RecordedDecision(HumanDecision):
    """Add the supervisor identity from the authenticated API session."""

    supervisor_id: int = Field(strict=True, gt=0)

class SupportState(TypedDict, total=False):
    """Checkpoint data shared by graph nodes, with explicit append reducers."""

    workflow_version: int
    run_id: str
    prompt_version: str
    request: str
    mode: Literal['demo', 'gemini']
    intent: str
    routing_reason: str
    order_id: str | None
    pending_question: dict | None
    followups: int
    messages: Annotated[list[AnyMessage], add_messages]
    evidence: Annotated[list[dict], operator.add]
    trace: Annotated[list[dict], operator.add]
    model_turns: int
    draft: str
    review: dict
    human_decision: dict
    return_proposal: dict
    return_id: str
    knowledge_retries: int
    knowledge_cache: str
    knowledge_generation: int
    knowledge_reference: dict
    error: str
    answer: str
    status: str
