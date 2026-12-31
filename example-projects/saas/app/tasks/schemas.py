"""Task schema."""

import fastapi_restly as fr

from ..projects.models import Project
from ..users.models import User
from .models import Task, TaskPriority, TaskStatus, TaskType


class TaskSchema(fr.TimestampsSchemaMixin, fr.IDSchema):
    """Schema for Task model.

    Conditional validation lives in TaskView.create/update: on update the
    rule needs the stored row, which a schema validator cannot see.
    """

    title: str
    description: str = ""
    status: TaskStatus = TaskStatus.TODO
    priority: TaskPriority = TaskPriority.MEDIUM
    task_type: TaskType = TaskType.TASK
    project_id: fr.MustExist[int, Project]
    assignee_id: fr.MustExist[int, User] | None = None
    parent_id: fr.MustExist[int, Task] | None = None

    # Type-specific fields (polymorphic)
    # Bug-specific
    severity: int | None = None
    steps_to_reproduce: str | None = None
    # Feature-specific
    story_points: int | None = None
    acceptance_criteria: str | None = None

    # Optimistic locking: SQLAlchemy counts it (app.tasks.models)
    version: fr.ReadOnly[int]

    # Stamped server-side by the model mixins (app.models).
    deleted_at: fr.ReadOnly[fr.UTCDatetime | None] = None
    created_by_id: fr.ReadOnly[int | None] = None
    updated_by_id: fr.ReadOnly[int | None] = None


class TaskUpdate(TaskSchema):
    """The body of ``PATCH /tasks/{id}``. A client can send the version that it
    has, and ``TaskView.update`` compares it."""

    version: fr.CustomWrite[int]


# The response schema that TaskView builds from TaskSchema. A route of
# another view that answers with tasks names it, so OpenAPI shows
# TaskResponse there, as on the CRUD routes of TaskView.
TaskResponse = fr.schemas.derive_response_schema(TaskSchema)
