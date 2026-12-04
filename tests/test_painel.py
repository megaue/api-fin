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


# ---- estratégias: resultado por perna, desmonte e realizado ----
from datetime import datetime  # noqa: E402

from app.painel import SEM_COTACAO, analisar_estrategia  # noqa: E402

_T = datetime(2026, 12, 3, 15, 0)


def _perna(lado, serie, prem, op=None, qtd_exec=None, px_exec=None):
    return {"lado": lado, "tipo": "PUT", "serie": serie, "strike": 10, "qtd_planejada": 100,
            "qtd_executada": qtd_exec, "preco_executado": px_exec, "premio_indicativo": prem,
            "operacao_opcao_id": op}


def _cot(ult, bid, ask, vb=1000, va=1000):
    return {"ultimo": ult, "ultimo_negocio_em": _T, "oferta_compra": bid, "oferta_venda": ask,
            "volume_oferta_compra": vb, "volume_oferta_venda": va, "intervalo_em": _T}


_EST = {k: None for k in ("id", "nome", "ativo_objeto", "vencimento", "data_entrada", "pernas", "pernas_executadas",
                          "credito_total", "risco_maximo", "ganho_maximo", "equilibrio_inferior",
                          "equilibrio_superior", "pop", "resultado_aberto")}


def test_trava_planejada_resultado_por_perna():
    ps = [_perna("Venda", "A598", 1.52), _perna("Compra", "A601", 2.11)]
    # venda: (1.52-1.82)*100 = -30 ; compra: (2.58-2.11)*100 = +47 (sinais conforme a regra do pedido)
    precos = {"A598": _cot(1.82, 1.80, 1.84), "A601": _cot(2.58, 2.55, 2.61)}
    r = analisar_estrategia(_EST, ps, precos, {})
    assert [l["resultado_nao_realizado"] for l in r["pernas_detalhe"]] == [Decimal("-30.00"), Decimal("47.00")]
    assert r["resultado_marcado"] == Decimal("17.00")
    assert r["base_entrada"] == "planejada" and r["estimado"] is True
    assert r["pernas_detalhe"][0]["entrada_fonte"] == "planejado"
    assert r["pernas_detalhe"][0]["preco_atual_fonte"] == "Último negócio"


def test_condor_desmonte_custo_e_resultado_distintos():
    # crédito inicial 20; débito de saída pelos últimos negócios 37 -> resultado -17 (conta do pedido)
    ps = [_perna("Venda", "V", 0.30), _perna("Compra", "C", 0.10)]
    precos = {"V": _cot(0.40, 0.38, 0.40), "C": _cot(0.03, 0.03, 0.04)}
    d = analisar_estrategia(_EST, ps, precos, {})["desmonte"]
    assert d["disponivel"] and d["custo_liquido_saida"] == Decimal("37.00")
    assert d["resultado"] == Decimal("-17.00")  # entrada +20, saída -37


def test_desmonte_captura_do_credito():
    ps = [_perna("Venda", "V", 0.30), _perna("Compra", "C", 0.10)]  # crédito 20
    precos = {"V": _cot(None, 0.18, 0.20), "C": _cot(None, 0.03, 0.03)}  # saída: -20 + 3 = -17
    d = analisar_estrategia(_EST, ps, precos, {})["desmonte"]
    assert d["custo_liquido_saida"] == Decimal("17.00") and d["resultado"] == Decimal("3.00")
    assert d["captura_credito_pct"] == Decimal("15.00")


def test_desmonte_sem_cotacao_ou_volume_insuficiente():
    ps = [_perna("Venda", "V", 0.30), _perna("Compra", "C", 0.10)]
    r = analisar_estrategia(_EST, ps, {"V": _cot(0.2, 0.18, 0.20, va=50)}, {})
    assert r["desmonte"]["disponivel"] is False and r["desmonte"]["mensagem"] == SEM_COTACAO
    assert len(r["desmonte"]["pendencias"]) == 2  # V: volume menor que a qtd; C: sem cotação


def test_base_mista_e_executada():
    ps = [_perna("Venda", "V", 0.30, qtd_exec=100, px_exec=0.35), _perna("Compra", "C", 0.10)]
    precos = {"V": _cot(0.20, 0.19, 0.21), "C": _cot(0.20, 0.19, 0.21)}
    r = analisar_estrategia(_EST, ps, precos, {})
    assert r["base_entrada"] == "mista" and r["estimado"] is True
    assert [l["entrada_fonte"] for l in r["pernas_detalhe"]] == ["executado", "planejado"]
    assert r["pernas_detalhe"][0]["preco_entrada"] == Decimal("0.35")


def test_realizado_parcial_separado_do_saldo_aberto():
    ps = [_perna("Venda", "V", 0.30, op=7)]
    lotes = {7: [{"id": 7, "lote_origem_id": None, "desfecho": None, "quantidade": 60, "resultado_tributavel": None},
                 {"id": 8, "lote_origem_id": 7, "desfecho": "Recompra", "quantidade": 40,
                  "resultado_tributavel": Decimal("5.50")}]}
    r = analisar_estrategia(_EST, ps, {"V": _cot(0.20, 0.19, 0.21)}, lotes)
    assert r["pernas_detalhe"][0]["qtd_aberta"] == 60
    assert r["realizado"] == {"resultado": Decimal("5.50"), "lotes": 1, "sem_resultado": 0, "parcial": True}
    assert r["resultado_marcado"] == Decimal("6.00") and not r["encerrada_integralmente"]


def test_estrutura_encerrada_integralmente():
    ps = [_perna("Venda", "V", 0.30, op=7)]
    lotes = {7: [{"id": 7, "lote_origem_id": None, "desfecho": "Recompra", "quantidade": 100,
                  "resultado_tributavel": Decimal("10")}]}
    r = analisar_estrategia(_EST, ps, {}, lotes)
    assert r["encerrada_integralmente"] and r["realizado"]["resultado"] == Decimal("10.00")
