import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

OP = {"data_abertura": "2026-12-01", "serie": "vale1", "tipo": "call", "quantidade": 100, "premio_unitario": 0.5}
EST = {"nome": "t", "ativo_objeto": "abev3", "data_entrada": "2026-12-01", "vencimento": "2026-12-18",
       "pernas": [{"lado": "Venda", "tipo": "CALL", "serie": "A1", "strike": 15, "quantidade": 100, "premio_unitario": 0.5}]}
H = {"Authorization": f"Bearer {settings.api_token}"}


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("m,url,body", [
    ("post", "/v1/opcoes/operacoes", OP), ("post", "/v1/opcoes/estrategias", EST),
    ("get", "/v1/opcoes/operacoes", None), ("get", "/v1/opcoes/estrategias", None)])
def test_exige_token(client, m, url, body):
    assert getattr(client, m)(url, **({"json": body} if body else {})).status_code == 401


@pytest.mark.parametrize("mut", [
    {"desfecho": "Recompra"},                                   # sem data_desfecho
    {"desfecho": "Venda", "data_desfecho": "2026-12-02"},       # Venda só para lado Compra
    {"desfecho": "Recompra", "data_desfecho": "2026-11-01"},    # desfecho antes da abertura
    {"quantidade": 0}, {"tipo": "FUT"}, {"serie": "A-1"}])
def test_operacao_invalida_422(client, mut):
    assert client.post("/v1/opcoes/operacoes", json={**OP, **mut}, headers=H).status_code == 422


def test_estrategia_invalida_422(client):
    assert client.post("/v1/opcoes/estrategias", json={**EST, "pernas": []}, headers=H).status_code == 422
    assert client.post("/v1/opcoes/estrategias", json={**EST, "vencimento": "2026-11-01"}, headers=H).status_code == 422
    p = EST["pernas"][0]
    assert client.post("/v1/opcoes/estrategias", json={**EST, "pernas": [p, p]}, headers=H).status_code == 422
