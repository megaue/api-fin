from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient

from app.main import app
from app.painel import apurar_ir, marcar, preco_atual
from app.config import settings


def op(d, regime, v):
    return {"data_desfecho": date.fromisoformat(d), "regime": regime, "resultado_tributavel": Decimal(v)}


def test_ir_compensa_prejuizo_na_mesma_categoria():
    r = apurar_ir([op("2026-01-10", "Comum", "-100"), op("2026-02-10", "Comum", "300"),
                   op("2026-02-11", "Day trade", "50")])
    fev = r[1]["categorias"]
    assert fev["swing"]["prejuizo_compensado"] == Decimal("100.00")
    assert fev["swing"]["base_calculo"] == Decimal("200.00") and fev["swing"]["imposto"] == Decimal("30.00")
    assert fev["day"]["imposto"] == Decimal("10.00")  # day trade não usa prejuízo do swing
    assert r[1]["imposto_devido"] == Decimal("40.00")


def test_prejuizo_parcial_e_acumulado():
    r = apurar_ir([op("2026-01-10", "Comum", "-500"), op("2026-02-10", "Comum", "200"), op("2026-03-10", "Comum", "400")])
    assert r[1]["categorias"]["swing"]["imposto"] == 0
    assert r[1]["categorias"]["swing"]["prejuizo_a_compensar"] == Decimal("300.00")
    assert r[2]["categorias"]["swing"]["base_calculo"] == Decimal("100.00")


def test_marcacao():
    assert marcar("Venda", 100, Decimal("1.00"), Decimal("0.40")) == Decimal("60.00")
    assert marcar("Compra", 100, Decimal("1.00"), Decimal("0.40")) == Decimal("-60.00")
    assert marcar("Venda", 100, Decimal("1"), None) is None
    assert preco_atual({"ultimo": None, "oferta_compra": 1, "oferta_venda": 2}) == Decimal("1.5")


def test_painel_exige_token():
    c = TestClient(app)
    assert c.get("/painel").status_code == 200  # a página não traz dados
    for rota in ("abertas", "ir", "historico"):
        assert c.get(f"/painel/api/{rota}").status_code in (401, 503)
        assert c.get(f"/painel/api/{rota}", headers={"Authorization": "Bearer errado"}).status_code in (401, 503)
    # o token da API do integrador não abre o painel
    assert c.get("/painel/api/ir", headers={"Authorization": f"Bearer {settings.api_token}"}).status_code in (401, 503)
