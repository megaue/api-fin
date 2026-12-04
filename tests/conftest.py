import os

import pytest

# valores fictícios para os testes que não tocam o banco (ex.: CI)
os.environ.setdefault("DATABASE_URL", "postgresql://x:x@localhost:5432/x")
os.environ.setdefault("API_TOKEN", "token-de-teste")
os.environ.setdefault("PAINEL_TOKEN", "painel-teste")

INTEGRACAO = os.environ.get("RUN_INTEGRATION") == "1"


def pytest_collection_modifyitems(config, items):
    if INTEGRACAO:
        return
    skip = pytest.mark.skip(reason="integração: defina RUN_INTEGRATION=1 (grava no banco configurado)")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
