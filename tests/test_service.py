import pytest
from pydantic import ValidationError

from app.schemas import CotacaoRequest
from datetime import datetime, timedelta, timezone

from app.service import ativo_objeto, situacao_liquidez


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


def test_situacao_liquidez():
    g = datetime(2026, 12, 4, 14, 20, tzinfo=timezone.utc)
    m = timedelta(minutes=1)
    f = lambda neg, col: situacao_liquidez(neg, col, g, 30, 15)
    assert f(g - 5 * m, g) == "negociando"
    assert f(g - 90 * m, g) == "sem_negocio_recente"   # coleta em dia, sem negócio
    assert f(g - 5 * m, g - 40 * m) == "coleta_parada"  # coleta atrasada vs ingestão geral
    assert f(None, None) == "coleta_parada"
    assert f(None, g) == "sem_negocio_recente"


def test_f_preserva_zero_e_ausente():
    from decimal import Decimal
    from app.service import _f
    assert _f(Decimal("0")) == 0.0 and _f(Decimal("0")) is not None
    assert _f(None) is None
    assert _f(Decimal("0.02")) == 0.02
