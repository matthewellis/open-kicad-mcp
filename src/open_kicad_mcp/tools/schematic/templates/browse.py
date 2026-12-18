# SPDX-License-Identifier: Apache-2.0
"""list_template_categories, search_templates and get_template."""

from __future__ import annotations

from collections import Counter
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .library import BY_ID, TEMPLATES, TemplateData

TemplateId = Annotated[str, Field(description="As search_templates gives it.")]


class CategoriesInput(ToolInput):
    pass


class CategoryCount(Record):
    category: str
    count: int


class CategoriesOutput(ToolOutput):
    categories: list[CategoryCount]
    total_templates: int


async def list_template_categories(args: CategoriesInput, ctx: ToolContext) -> CategoriesOutput:
    counts = Counter(template.category for template in TEMPLATES)
    return CategoriesOutput(
        categories=[CategoryCount(category=c, count=n) for c, n in sorted(counts.items())],
        total_templates=len(TEMPLATES),
    )


class SearchInput(ToolInput):
    query: Annotated[
        str, Field(description="Words that must all occur. May be empty with a category.")
    ]
    category: Annotated[
        str | None, Field(description='An area such as "power", or a whole "power/regulator".')
    ] = None


class TemplateSummary(Record):
    id: str
    name: str
    category: str
    description: str
    tags: list[str]
    component_count: int


class SearchOutput(ToolOutput):
    query: str
    count: int
    templates: list[TemplateSummary]


async def search_templates(args: SearchInput, ctx: ToolContext) -> SearchOutput:
    words, category = args.query.casefold().split(), (args.category or "").strip().casefold()
    if not words and not category:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give a query or a category.",
            field="query",
            reason="empty_query",
        )
    found = [t for t in TEMPLATES if _matches(t, words, category)]
    return SearchOutput(
        query=args.query,
        count=len(found),
        templates=[
            TemplateSummary(
                id=t.id,
                name=t.name,
                category=t.category,
                description=t.description,
                tags=t.tags,
                component_count=len(t.components),
            )
            for t in found
        ],
    )


def _matches(template: TemplateData, words: list[str], category: str) -> bool:
    if category and category not in (template.category, template.category.partition("/")[0]):
        return False
    texts = [template.id, template.name, template.description, *template.tags]
    return all(any(word in text.casefold() for text in texts) for word in words)


class GetTemplateInput(ToolInput):
    template_id: TemplateId


class GetTemplateOutput(ToolOutput, TemplateData):
    pass


async def get_template(args: GetTemplateInput, ctx: ToolContext) -> GetTemplateOutput:
    return GetTemplateOutput.model_validate(find(args.template_id).model_dump(by_alias=True))


def find(template_id: str) -> TemplateData:
    if (template := BY_ID.get(template_id)) is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no template {template_id}. Use search_templates to find one.",
            what="template",
            name=template_id,
            available=list(BY_ID),
        )
    return template
