"""#1678: the tool that refuses a task over the delegation limit states that
limit in the task field the model reads before it writes the request."""

from __future__ import annotations


def test_task_field_states_the_limit():
    import specialist_limits
    import tools

    props = tools.delegate_to_agent.input_schema.get("properties", {})
    task_desc = props.get("task", {}).get("description", "")
    assert f"{specialist_limits._MAX_TASK_CHARS:,}" in task_desc
    context_desc = props.get("context", {}).get("description", "")
    assert f"{specialist_limits._MAX_CONTEXT_CHARS:,}" in context_desc
