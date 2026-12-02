import pytest
from pydantic import ValidationError

from app.schemas import CotacaoRequest
from app.service import ativo_objeto


def test_ativo_objeto():
    assert ativo_objeto("Opc Venda PETR4 18/12/2026 41,16 (EURO)") == "PETR4"
    assert ativo_objeto("Opc Compra AXIA3 18/12/2026 54,00 (AMER)") == "AXIA3"
    assert ativo_objeto("Petrobras PN N2") is None
    assert ativo_objeto(None) is None


def req(periodo, codigos=("petrx429", "PETRX429")):
    return CotacaoRequest(codigos=list(codigos), periodo=periodo)


def test_codigos_normalizados_sem_duplicata():
    assert req({"ultimos_minutos": 5}).codigos == ["PETRX429"]


@pytest.mark.parametrize("periodo", [
    {},
    {"ultimos_minutos": 0},
    {"ultimos_minutos": 5, "inicio": "2026-12-02T16:10:00-03:00", "fim": "2026-12-02T17:10:00-03:00"},
    {"inicio": "2026-12-02T16:10:00-03:00"},
    {"inicio": "2026-12-02T16:10:00", "fim": "2026-12-02T17:10:00"},  # sem fuso
    {"inicio": "2026-12-02T18:00:00-03:00", "fim": "2026-12-02T17:10:00-03:00"},
])
def test_periodo_invalido(periodo):
    with pytest.raises(ValidationError):
        req(periodo)
