"""Write the OpenAPI document, including EVERY contract model, for `pnpm gen:api`.

FastAPI only emits schemas used by routes; the front end needs all contracts from
day 1, so we merge them into components.schemas.

    uv run python -m skycheck.api.export_openapi > openapi.json
"""

from __future__ import annotations

import inspect
import json
import sys
from typing import Any

from pydantic import BaseModel
from pydantic.json_schema import models_json_schema

from skycheck import contracts
from skycheck.api.main import create_app
from skycheck.config import Settings


def contract_models() -> list[type[BaseModel]]:
    return [
        obj
        for _, obj in inspect.getmembers(contracts, inspect.isclass)
        if issubclass(obj, contracts.Contract) and obj is not contracts.Contract
    ]


def build() -> dict[str, Any]:
    doc = create_app(Settings(skycheck_role="api")).openapi()
    _, defs = models_json_schema(
        [(m, "serialization") for m in contract_models()],
        ref_template="#/components/schemas/{model}",
    )
    schemas = doc.setdefault("components", {}).setdefault("schemas", {})
    for name, schema in defs.get("$defs", {}).items():
        schemas.setdefault(name, schema)
    return doc


def main() -> None:
    json.dump(build(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
