"""View Planner — generates a structured dashboard plan for user approval.

The view designer agent calls plan_dashboard BEFORE building. The plan
describes what will be built: template, rows, widgets, data sources.
The user approves or adjusts, then the agent executes.
"""

from __future__ import annotations

from .decorators import beta_tool


@beta_tool
def plan_dashboard(
    title: str,
    rows: str,
    template: str = "",
) -> str:
    """Present a dashboard plan to the user for approval BEFORE building it.
    Call this INSTEAD of create_dashboard, then end your reply with the plan.
    create_dashboard will not save in the same turn as a plan; after the user
    approves, call the data tools and create_dashboard. Skip planning when the
    user says they do not need to check a plan, or when adding to an existing view.

    Args:
        title: Proposed dashboard title.
        rows: A structured description of each row, formatted as:
              "Row 1 — Metric Cards: CPU Usage (sparkline), Memory Usage (sparkline), Nodes Ready, Pods Running
               Row 2 — Charts: CPU by Namespace (stacked_area, 1h), Memory by Namespace (stacked_area, 1h)
               Row 3 — Table: Pod Status (name, status, restarts, node, age)"
        template: Deprecated — layout is now automatic. Ignored if provided.
    """
    from .request_context import current_turn

    turn = current_turn()
    if turn is not None:
        turn.planned_dashboard = True

    plan_lines = [
        f"## Dashboard Plan: {title}",
        "",
        "**Layout:** follows these rows when their widget titles are passed to create_dashboard(rows=...)",
        "",
    ]

    # Parse and format rows
    for row_line in rows.strip().split("\n"):
        row_line = row_line.strip()
        if row_line.startswith("Row"):
            plan_lines.append(f"**{row_line}**")
        elif row_line.startswith("-"):
            plan_lines.append(row_line)
        else:
            plan_lines.append(f"- {row_line}")

    # No required widget mix: this used to tell the model to "fix" any plan
    # without metric cards, charts and a table. The rows are kept as planned
    # and passed to create_dashboard(rows=...) so the layout follows them.

    plan_lines.append("")
    plan_lines.append("Shall I build this? You can ask me to add/remove widgets or adjust the layout.")
    plan_lines.append("")
    plan_lines.append(
        "(To the assistant: show this plan and end your reply. Do not build or save the dashboard "
        "until the user answers; create_dashboard will not save in this turn.)"
    )

    return "\n".join(plan_lines)
