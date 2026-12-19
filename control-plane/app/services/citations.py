"""Deterministic checks of supplied DeerFlow citations, never a retrieval provider."""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# Unified KnowledgeSource and native RAGFlow hit IDs have different namespaces.
SOURCE_ID = r"^[a-f0-9]{32}(-[1-9][0-9]{0,2})?$"
LINK = re.compile(r"\[(?:\\.|[^\[\]\\\n])+\]\(#(?:user-content-)?knowledge-([^\s)]*)\)")
UNIFIED = re.compile(r"source-([a-f0-9]{32})")
NATIVE = re.compile(r"[a-f0-9]{32}-[1-9][0-9]{0,2}")
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=SOURCE_ID)
    title: str = Field(min_length=1, max_length=500)
    excerpt: str = Field(min_length=1, max_length=4000)
    required: bool = True


class ReviewCase(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(min_length=1, max_length=16000)
    sources: list[Evidence] = Field(min_length=1, max_length=20)
    terms: list[Term] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def check_references(self):
        if len({s.id for s in self.sources}) != len(self.sources):
            raise ValueError("同一份样例中的来源 ID 不能重复。")
        if not any(s.required for s in self.sources):
            raise ValueError("至少要有一个必引来源。")
        return self


def evaluate(case: ReviewCase) -> dict:
    available = {s.id for s in case.sources}
    required = {s.id for s in case.sources if s.required}
    cited = set()
    invalid = 0
    for match in LINK.finditer(case.answer):
        target = match[1]
        if unified := UNIFIED.fullmatch(target):
            cited.add(unified[1])
        elif NATIVE.fullmatch(target):
            cited.add(target)
        else:
            invalid += 1
    body = LINK.sub("", case.answer)
    # Incomplete or bare anchors cannot satisfy a required reference.
    invalid += body.count("#knowledge-") + body.count("#user-content-knowledge-")
    missing_terms = sorted({t for t in case.terms if t not in body})
    unknown = cited - available
    missing = required - cited
    return {
        "passed": not (invalid or unknown or missing or missing_terms),
        "matched": len(available & cited),
        "cited": len(cited),
        "required": len(required),
        "covered": len(required & cited),
        "missing": sorted(missing),
        "unknown": sorted(unknown),
        "invalid": invalid,
        "missing_terms": missing_terms,
    }
