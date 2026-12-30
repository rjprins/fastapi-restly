"""``fr.CustomWrite`` keeps the type of the field, also around another marker."""

from typing import assert_type

import fastapi_restly as fr


class ArticleSchema(fr.BaseSchema):
    title: str
    tag_names: fr.WriteOnly[fr.CustomWrite[list[str]]]
    note: fr.CustomWrite[str | None] = None


data = ArticleSchema(title="Hello", tag_names=["news"])
assert_type(data.tag_names, list[str])
assert_type(data.note, str | None)
