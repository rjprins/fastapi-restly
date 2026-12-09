from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Response
from sqlalchemy.orm import DeclarativeBase, Mapped

import fastapi_restly as fr

app = FastAPI()


def current_tenant_id() -> int:
    return 1


class Base(fr.ModelDefaults, DeclarativeBase):
    pass


class Project(fr.IDMixin, Base):
    tenant_id: Mapped[int]
    name: Mapped[str]


class ProjectSchema(fr.IDSchema[Project]):
    tenant_id: int
    name: str


class Current(fr.ContextNamespace):
    tenant_id: fr.ContextParam[int]


async def bind_tenant(
    tenant_id: Annotated[int, Depends(current_tenant_id)],
) -> AsyncIterator[None]:
    with Current.bind(tenant_id=tenant_id):
        yield


class TenantScopedView(
    fr.AsyncRestView[Project, ProjectSchema, ProjectSchema, ProjectSchema, int]
):
    prefix = "/tenants"
    model = Project
    schema = ProjectSchema
    dependencies = [Depends(bind_tenant)]
    scope = fr.where_clause(Project.tenant_id == Current.tenant_id)


@fr.include_view(app)
class ProjectView(TenantScopedView):
    prefix = "/projects"


@fr.include_view(app)
class CustomProjectView(
    fr.AsyncRestView[Project, ProjectSchema, ProjectSchema, ProjectSchema, int]
):
    prefix = "/custom-projects"
    model = Project
    schema = ProjectSchema

    # Custom endpoint methods override the inherited ``*_endpoint`` methods. They
    # must NOT be named after the business methods (get_many/create/...), which
    # would shadow them and make handle_<verb> -> self.<verb> recurse.
    @fr.get("/")
    async def get_many_endpoint(self, list_params: Any) -> list[ProjectSchema]:
        result = await self.handle_get_many(list_params)
        return [await self.to_single_response(obj) for obj in result.objects]

    @fr.get("/{id}")
    async def get_one_endpoint(self, id: int) -> ProjectSchema:
        return await self.to_single_response(await self.handle_get_one(id))

    @fr.post("/")
    async def create_endpoint(self, schema_obj: ProjectSchema) -> ProjectSchema:
        return await self.to_single_response(await self.handle_create(schema_obj))

    @fr.patch("/{id}")
    async def update_endpoint(
        self, id: int, schema_obj: ProjectSchema
    ) -> ProjectSchema:
        return await self.to_single_response(await self.handle_update(id, schema_obj))

    @fr.delete("/{id}")
    async def delete_endpoint(self, id: int) -> Response:
        await self.handle_delete(id)
        return Response(status_code=204)
