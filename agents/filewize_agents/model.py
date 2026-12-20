import re

from azure.ai.projects.aio import AIProjectClient
from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from openai import APIError
from pydantic import ValidationError

from .bindings import AgentFailure
from .contracts import Action, ModelTurn


def _invalid_action_code(error: ValidationError) -> str:
    """Content-safe code: the failing field and rule, never the model's output."""
    first = error.errors(include_input=False, include_context=False, include_url=False)[0]
    location = "_".join(str(part) for part in first["loc"] if not isinstance(part, int))
    rule = (
        first["msg"].removeprefix("Value error, ")
        if first["type"] == "value_error"
        else first["type"]
    )
    detail = re.sub(r"[^a-z0-9]+", "_", f"{location}_{rule}".lower()).strip("_")[:50]
    return f"model_action_invalid_{detail}" if detail else "model_action_invalid"


def _action_json(response) -> str:
    """The single structured action in a response.

    The service sometimes returns the same strict-schema message twice; the SDK's
    `output_text` concatenates them into invalid JSON. Accept repeated messages only
    when byte-identical, so a conflicting or refused output still fails closed.
    """
    messages: list[str] = []
    for item in response.output or []:
        if item.type != "message":
            continue
        parts = item.content or []
        if any(part.type != "output_text" for part in parts):
            raise AgentFailure("model_response_incomplete")
        messages.append("".join(part.text for part in parts))
    if not messages or not all(messages):
        raise AgentFailure("model_response_incomplete")
    if len(set(messages)) != 1:
        raise AgentFailure("model_action_invalid")
    return messages[0]


class FoundryPlanner:
    def __init__(self, project_endpoint: str, model: str):
        self.project_endpoint = project_endpoint
        self.model = model

    async def choose(self, instructions: str, payload: str) -> ModelTurn:
        try:
            async with (
                ManagedIdentityCredential(logging_enable=False) as credential,
                AIProjectClient(
                    endpoint=self.project_endpoint,
                    credential=credential,
                    logging_enable=False,
                ) as project,
            ):
                async with project.get_openai_client(max_retries=0) as client:
                    response = await client.responses.create(
                        model=self.model,
                        instructions=instructions,
                        input=payload,
                        store=False,
                        text={
                            "format": {
                                "type": "json_schema",
                                "name": "case_action",
                                "strict": True,
                                "schema": Action.model_json_schema(),
                            }
                        },
                    )
        except (AzureError, APIError):
            raise AgentFailure("model_dependency_failed") from None
        if response.status != "completed" or response.usage is None:
            raise AgentFailure("model_response_incomplete")
        action_json = _action_json(response)
        try:
            return ModelTurn(
                action=Action.model_validate_json(action_json),
                total_tokens=response.usage.total_tokens,
            )
        except ValidationError as error:
            raise AgentFailure(_invalid_action_code(error)) from None
