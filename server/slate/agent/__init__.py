import os

from slate.agent.agent import Agent
from slate.agent.managed import ManagedAgent
from slate.tasks.service import TASK_INSTRUCTIONS


def create_agent(**options) -> Agent | ManagedAgent:
    harness = os.getenv("SLATE_HARNESS", "hermes")
    if harness == "hermes":
        return Agent(**options)
    if harness == "openai":
        return ManagedAgent(**options)
    raise ValueError(f"Unknown SLATE_HARNESS: {harness}")


def create_task_agent() -> Agent | ManagedAgent:
    return create_agent(instructions=TASK_INSTRUCTIONS)
