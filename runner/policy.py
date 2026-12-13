"""Frozen deterministic policy. Same persisted observations -> same next action."""
import random
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Action:
    step: int
    tool: str
    args: dict = field(default_factory=dict)

    @property
    def logical_action_id(self) -> str:
        return f"{self.step:02d}_{self.tool}"


def make_task(seed: int) -> dict:
    """Task input derived from the seed (decides the high/low priority branch)."""
    return {"seed": seed, "priority": "high" if random.Random(seed).random() < 0.5 else "low"}


def next_action(task: dict, history: list[dict]) -> Action | None:
    """history: completed steps in order, each {"step", "tool", "result"}."""
    n = len(history)
    if n == 0:
        return Action(1, "create_case", {"title": f"case-{task['seed']}", "priority": task["priority"]})
    if n == 1:
        return Action(2, "inspect_case", {})
    high = history[1]["result"]["priority"] == "high"   # branch on a persisted observation
    if n == 2:
        return Action(3, "escalate" if high else "write_summary", {})
    if n == 3:
        return Action(4, "queue_notification", {"branch": history[2]["tool"]})
    if n == 4:
        return Action(5, "reserve_credit", {"amount": 10 if high else 5})
    return None
