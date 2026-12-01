from datetime import date
from typing import Literal
from pydantic import BaseModel, Field, model_validator, ConfigDict


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class ModelChoice(Strict):
    model: str = Field(max_length=128, pattern=r'^GigaChat(?:[-A-Za-z0-9_.:]+)?$')


class DocumentVisibility(Strict):
    hidden: bool


class ProjectInput(Strict):
    name: str = Field(min_length=1, max_length=200)
    building_label: str = Field(default='', max_length=500)
    engineering_system: str = Field(min_length=1, max_length=200)


class CellInput(Strict):
    column_key: Literal['normative_parameters', 'tolerance']
    value: str | int | float | None = None
    unit: str | None = None


class WorkInput(Strict):
    external_id: str | None = None
    original_work_name: str = Field(min_length=1, max_length=2000)
    engineering_system: str = Field(min_length=1, max_length=200)
    equipment: str | None = None
    zone: str | None = None
    room: str | None = None
    parameter_label: str = Field(min_length=1, max_length=500)
    cells: list[CellInput] = Field(min_length=2, max_length=2)

    @model_validator(mode='after')
    def unique_columns(self):
        if len({c.column_key for c in self.cells}) != 2:
            raise ValueError('Both distinct target columns are required')
        return self


class ChecklistInput(Strict):
    title: str = Field(min_length=1, max_length=300)
    works: list[WorkInput] = Field(min_length=1, max_length=10000)


class CellEdit(Strict):
    value: str | int | float | None


class MessageInput(Strict):
    content: str = Field(min_length=1, max_length=8000)
    feedback: Literal['clarification', 'not_useful'] = 'clarification'


class VersionEdit(Strict):
    document_family_id: str = Field(min_length=1, max_length=200)
    revision_date: date | None = None
    revision_label: str | None = None


class Match(Strict):
    fragment_id: str
    quote: str = Field(min_length=1)
    relation: Literal['direct', 'indirect', 'manual_review']
    context_confirmed: bool = False
    value: str | None = None
    unit: str | None = None
    explanation: str = Field(min_length=1, max_length=2000)


class Evaluation(Strict):
    matches: list[Match]
    clarification: str | None = Field(default=None, max_length=1000)


class Metadata(Strict):
    engineering_systems: list[str] = []
    equipment: list[str] = []
    zones: list[str] = []
    section: str | None = None
    table_label: str | None = None
    sheet_number: str | None = None


# Public responses: internal paths, credentials and embedding vectors are excluded.
class Public(BaseModel):
    model_config = ConfigDict(extra='ignore')


class Coverage(Public):
    documents_total: int
    documents_available: int
    partial: bool


class ProjectView(ProjectInput):
    model_config = ConfigDict(extra='ignore')
    id: str
    index_version: int
    created_at: str
    updated_at: str
    checklists: list[dict] = []
    coverage: Coverage | None = None
    jobs: list[dict] = []


class CellView(CellInput):
    model_config = ConfigDict(extra='ignore')
    id: str
    project_id: str
    checklist_id: str
    work_item_id: str
    order: int
    status: Literal['pending', 'in_progress', 'skipped', 'confirmed']
    confirmed_at: str | None
    revision: int


class WorkView(Public):
    id: str
    external_id: str | None = None
    order: int
    original_work_name: str
    engineering_system: str
    equipment: str | None = None
    zone: str | None = None
    room: str | None = None
    parameter_label: str
    cells: list[CellView]


class ChecklistView(Public):
    id: str
    project_id: str
    title: str
    created_at: str
    works: list[WorkView]
    summary: dict[str, int]


class TransitionView(Public):
    cell: CellView
    next_cell_id: str | None


class RunView(Public):
    cached: bool = False
    id: str
    project_id: str
    cell_id: str
    request_revision: int
    index_version: int
    status: Literal['queued', 'running', 'completed', 'failed', 'interrupted']
    kind: Literal['exact_value', 'sources_only', 'not_found', 'needs_clarification', 'no_new_sources'] | None
    error: str | None
    explanation: str | None = None
    query: str | None = None
    demo: bool
    coverage: Coverage
    source_count: int
    processed_fragments: int
    clarifications_needed: list[str] = []
    created_at: str
    updated_at: str


class SourceView(Match):
    model_config = ConfigDict(extra='ignore')
    id: str
    run_id: str
    project_id: str
    document_version_id: str
    document_id: str
    filename: str
    page: int
    sheet_number: str | None = None
    section: str | None = None
    table_label: str | None = None
    extraction_method: str
    revision_unknown: bool
    archived: bool = False
    url: str
    score: float


class SourcesView(Public):
    total: int
    items: list[SourceView]
    next_offset: int | None


class Stamp(Strict):
    sheet_number: str | None = None
    document_code: str | None = None
    sheet_title: str | None = None
    object_name: str | None = None
    stage: str | None = None
    stamp_revision: str | None = None
    stamp_date: str | None = None
    stamp_status: Literal['readable','uncertain','not_found','failed']
