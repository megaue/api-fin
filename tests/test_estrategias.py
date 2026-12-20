from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.estrategias import conferir, decodificar_serie, resumir
from app.main import app

V = date(2027, 1, 15)  # janeiro: CALL = letra A, PUT = letra M


def P(lado, tipo, serie, strike, premio, qtd=100):
    return {"lado": lado, "tipo": tipo, "serie": serie, "strike": strike, "quantidade": qtd, "premio_unitario": premio}


BULL_PUT = [P("Compra", "PUT", "PETRM280", 28, 0.40), P("Venda", "PUT", "PETRM300", 30, 1.10)]
BULL_CALL = [P("Compra", "CALL", "PETRA300", 30, 1.20), P("Venda", "CALL", "PETRA320", 32, 0.50)]
BEAR_CALL = [P("Venda", "CALL", "PETRA320", 32, 0.90), P("Compra", "CALL", "PETRA340", 34, 0.30)]
BEAR_PUT = [P("Compra", "PUT", "PETRM300", 30, 1.30), P("Venda", "PUT", "PETRM280", 28, 0.50)]
IC = [P("Compra", "PUT", "PETRM260", 26, 0.20), P("Venda", "PUT", "PETRM280", 28, 0.60),
      P("Venda", "CALL", "PETRA340", 34, 0.55), P("Compra", "CALL", "PETRA360", 36, 0.15)]


def test_decodificar_serie():
    assert decodificar_serie("PETRA300") == ("CALL", 1)
    assert decodificar_serie("petrx300") == ("PUT", 12)
    assert decodificar_serie("BOVAL1200W2") == ("CALL", 12)
    assert decodificar_serie("A1") is None


@pytest.mark.parametrize("tipo,pernas", [("trava_alta_credito", BULL_PUT), ("trava_alta_debito", BULL_CALL),
                                         ("trava_baixa_credito", BEAR_CALL), ("trava_baixa_debito", BEAR_PUT),
                                         ("iron_condor", IC)])
def test_montagens_corretas(tipo, pernas):
    c = conferir(tipo, pernas, V, "PETR4")
    assert c["valida"], c["erros"]
    assert c["avisos"] == []


def test_resumo_credito_igual_formula_antiga():
    r = resumir("trava_alta_credito", BULL_PUT)
    assert r["fluxo"] == "crédito"
    assert r["credito_total"] == Decimal("70.00") == r["ganho_maximo"]
    assert r["risco_maximo"] == Decimal("130.00")          # 2 × 100 − 70
    assert r["equilibrio_inferior"] == Decimal("29.30") and r["equilibrio_superior"] is None
    # sem tipo (estratégias antigas / personalizada): mesma conta
    assert resumir(None, BULL_PUT)["ganho_maximo"] == Decimal("70.00")


def test_resumo_debito():
    r = resumir("trava_alta_debito", BULL_CALL)
    assert r["fluxo"] == "débito" and r["credito_total"] == Decimal("-70.00")
    assert r["ganho_maximo"] == Decimal("130.00") and r["risco_maximo"] == Decimal("70.00")
    assert r["equilibrio_superior"] == Decimal("30.70") and r["equilibrio_inferior"] is None
    r = resumir("trava_baixa_debito", BEAR_PUT)
    assert r["ganho_maximo"] == Decimal("120.00") and r["risco_maximo"] == Decimal("80.00")
    assert r["equilibrio_inferior"] == Decimal("29.20")


def test_resumo_iron_condor():
    r = resumir("iron_condor", IC)
    assert r["ganho_maximo"] == Decimal("80.00") and r["risco_maximo"] == Decimal("120.00")
    assert (r["equilibrio_inferior"], r["equilibrio_superior"]) == (Decimal("27.20"), Decimal("34.80"))


def _erros(tipo, pernas, **kw):
    c = conferir(tipo, pernas, kw.pop("venc", V), "PETR4", **kw)
    assert not c["valida"]
    return " | ".join(c["erros"])


def test_strikes_invertidos():
    inv = [P("Compra", "PUT", "PETRM300", 30, 0.40), P("Venda", "PUT", "PETRM280", 28, 1.10)]
    assert "PUT vendida deve ser MAIOR" in _erros("trava_alta_credito", inv)
    ic = [dict(x) for x in IC]
    ic[2]["strike"], ic[2]["serie"] = 27, "PETRA270"
    assert "strikes devem crescer" in _erros("iron_condor", ic)


def test_lado_ou_tipo_errado():
    assert "precisa de Compra PUT, Venda PUT" in _erros("trava_alta_credito", BULL_CALL)
    assert "tem 4 pernas" in _erros("iron_condor", BULL_PUT)


def test_credito_x_debito():
    assert "deveria ser débito" in _erros("trava_alta_debito", [P("Compra", "CALL", "PETRA300", 30, 0.5),
                                                               P("Venda", "CALL", "PETRA320", 32, 0.9)])
    assert "deveria ser crédito" in _erros("trava_baixa_credito", [P("Venda", "CALL", "PETRA320", 32, 0.3),
                                                                  P("Compra", "CALL", "PETRA340", 34, 0.9)])


def test_quantidades_diferentes():
    ps = [P("Compra", "PUT", "PETRM280", 28, 0.40, 100), P("Venda", "PUT", "PETRM300", 30, 1.10, 200)]
    assert "mesma quantidade" in _erros("trava_alta_credito", ps)


def test_serie_x_tipo_e_mes():
    ps = [P("Compra", "PUT", "PETRA280", 28, 0.40), P("Venda", "PUT", "PETRM300", 30, 1.10)]
    assert "é de CALL, não de PUT" in _erros("trava_alta_credito", ps)
    assert "vence em jan" in _erros("trava_alta_credito", BULL_PUT, venc=date(2027, 2, 19))
    # na personalizada, mês diferente é só aviso (ex.: calendário)
    c = conferir("personalizada", BULL_PUT, date(2027, 2, 19), "PETR4")
    assert c["valida"] and any("vence em jan" in a for a in c["avisos"])


def test_ativos_diferentes():
    ps = [P("Compra", "PUT", "VALEM280", 28, 0.40), P("Venda", "PUT", "PETRM300", 30, 1.10)]
    assert "ativos diferentes" in _erros("trava_alta_credito", ps)


def test_cadastro_da_serie():
    cad = {"PETRM300": {"strike": Decimal("29.50"), "vencimento": V}, "PETRM280": {"strike": 28, "vencimento": V}}
    assert "cadastro da série diz 29.50" in _erros("trava_alta_credito", BULL_PUT, cadastro=cad)
    cad = {"PETRM300": {"strike": 30, "vencimento": date(2027, 1, 8)}}
    e = _erros("trava_alta_credito", BULL_PUT, cadastro=cad)
    assert "pelo cadastro" in e
    c = conferir("trava_alta_credito", BULL_PUT, V, "PETR4", cadastro={})
    assert c["valida"] and len([a for a in c["avisos"] if "não cadastrada" in a]) == 2


def test_tipo_desconhecido():
    assert not conferir("borboleta", BULL_PUT, V)["valida"]


# ---------- API (sem banco: só validação de entrada e autenticação) ----------
H = {"Authorization": f"Bearer {settings.api_token}"}
EST = {"nome": "t", "ativo_objeto": "petr4", "data_entrada": "2026-12-20", "vencimento": "2027-01-15",
       "tipo_estrategia": "trava_alta_credito", "pernas": BULL_PUT}


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_validar_exige_token(client):
    assert client.post("/v1/opcoes/estrategias/validar", json=EST).status_code == 401
    assert client.post("/painel/api/lancamentos/estrategias/validar", json=EST).status_code == 401


def test_tipo_estrategia_invalido_422(client):
    r = client.post("/v1/opcoes/estrategias", json={**EST, "tipo_estrategia": "borboleta"}, headers=H)
    assert r.status_code == 422


# ---------- montar com lançamentos existentes ----------
HP = {"Authorization": "Bearer painel-teste"}


def test_vincular_exige_token(client):
    corpo = {"tipo_estrategia": "iron_condor", "operacao_ids": [1, 2, 3, 4]}
    for url in ("/painel/api/lancamentos/estrategias/vincular", "/painel/api/lancamentos/estrategias/vincular/validar"):
        assert client.post(url, json=corpo).status_code == 401
    assert client.get("/painel/api/lancamentos/estrategias/elegiveis").status_code == 401


@pytest.mark.parametrize("corpo", [
    {"tipo_estrategia": "iron_condor", "operacao_ids": []},
    {"tipo_estrategia": "iron_condor", "operacao_ids": [1, 1, 2, 3]},
    {"tipo_estrategia": "borboleta", "operacao_ids": [1, 2]},
    {"operacao_ids": [1, 2]}])
def test_vincular_entrada_invalida_422(client, corpo):
    assert client.post("/painel/api/lancamentos/estrategias/vincular", json=corpo, headers=HP).status_code == 422
