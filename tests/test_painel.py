from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient

from app.main import app
from app.painel import apurar_ir, marcar, preco_atual, resultados_acoes_ir
from app.config import settings

D = Decimal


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


def venda(d, v, valor="50000", regime="Comum", exercicio=False):
    return {"data": date.fromisoformat(d), "regime": regime, "resultado": Decimal(v), "valor_venda": Decimal(valor),
            "exercicio_opcao": exercicio}


def test_prejuizo_em_acao_compensa_lucro_em_opcao():
    r = apurar_ir([op("2026-02-10", "Comum", "1000")], [venda("2026-01-10", "-400")])
    fev = r[1]["categorias"]["swing"]
    assert r[0]["categorias"]["swing"]["prejuizo_a_compensar"] == Decimal("400.00")
    assert fev["prejuizo_compensado"] == Decimal("400.00") and fev["imposto"] == Decimal("90.00")


def test_prejuizo_em_opcao_compensa_lucro_em_acao_no_mesmo_mes():
    r = apurar_ir([op("2026-03-05", "Comum", "-300")], [venda("2026-03-20", "1000")])
    sw = r[0]["categorias"]["swing"]
    assert sw["resultado_opcoes"] == Decimal("-300.00") and sw["resultado_acoes"] == Decimal("1000.00")
    assert sw["base_calculo"] == Decimal("700.00") and sw["imposto"] == Decimal("105.00")


def test_isencao_20_mil_so_para_lucro_de_acoes():
    r = apurar_ir([op("2026-04-02", "Comum", "200")], [venda("2026-04-10", "1500", valor="18000")])
    sw = r[0]["categorias"]["swing"]
    assert sw["acoes_isento"] == Decimal("1500.00")
    assert sw["base_calculo"] == Decimal("200.00") and sw["imposto"] == Decimal("30.00")  # opção não é isenta
    assert r[0]["resultado_mes"] == Decimal("1700.00")


def test_prejuizo_de_acoes_em_mes_isento_continua_compensavel():
    r = apurar_ir([op("2026-06-10", "Comum", "1000")], [venda("2026-05-10", "-600", valor="5000")])
    assert r[0]["categorias"]["swing"]["acoes_isento"] == 0
    assert r[1]["categorias"]["swing"]["prejuizo_compensado"] == Decimal("600.00")


def test_venda_por_exercicio_conta_no_limite_mas_nao_no_resultado():
    r = apurar_ir([], [venda("2026-07-01", "0", valor="15000", exercicio=True), venda("2026-07-02", "800", valor="9000")])
    sw = r[0]["categorias"]["swing"]
    assert sw["vendas_acoes"] == Decimal("24000.00") and sw["acoes_isento"] == 0
    assert sw["imposto"] == Decimal("120.00")


def test_day_trade_de_acoes_nao_compensa_com_comum():
    r = apurar_ir([op("2026-08-10", "Comum", "500")], [venda("2026-08-11", "-500", regime="Day trade")])
    c = r[0]["categorias"]
    assert c["swing"]["imposto"] == Decimal("75.00")
    assert c["day"]["prejuizo_a_compensar"] == Decimal("500.00")
    r = apurar_ir([op("2026-09-10", "Day trade", "800")], [venda("2026-08-11", "-500", regime="Day trade")])
    assert r[1]["categorias"]["day"]["base_calculo"] == Decimal("300.00")
    assert r[1]["categorias"]["day"]["imposto"] == Decimal("60.00")


def L(id_, d, tipo, q, pr, tx=0, regime="Comum", exercicio=False):
    return {"id": id_, "data": date.fromisoformat(d), "ativo": "PETR4", "tipo": tipo, "quantidade": q, "preco": pr,
            "taxas": tx, "regime": regime, "exercicio_opcao": exercicio, "cancelado_em": None}


def test_resultados_acoes_ir():
    itens, pend = resultados_acoes_ir([
        L(1, "2026-01-02", "compra", 100, 10), L(2, "2026-01-03", "compra", 100, 20),
        L(3, "2026-01-05", "venda", 50, 18, tx=5),
        L(4, "2026-01-06", "compra", 200, 30, regime="Day trade"), L(5, "2026-01-06", "venda", 200, 31, tx=10, regime="Day trade"),
        L(6, "2026-01-07", "venda", 50, 25, exercicio=True),
        L(7, "2026-01-08", "compra", 10, 30, regime="Day trade"),
    ])
    comum = [i for i in itens if i["regime"] == "Comum"]
    assert comum[0]["resultado"] == Decimal("145") and comum[0]["valor_venda"] == Decimal("900")
    assert comum[1]["resultado"] == 0 and comum[1]["exercicio_opcao"]
    dt = next(i for i in itens if i["regime"] == "Day trade")
    assert dt["resultado"] == Decimal("190") and dt["valor_venda"] == Decimal("6200")
    assert len(pend) == 1 and pend[0]["ids"] == [7]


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


def test_movimentos_do_mes_juntam_opcoes_acoes_e_minicontratos():
    from app.painel import movimentos
    d10, d21 = date(2026, 12, 10), date(2026, 12, 21)
    op = lambda id_, lote, q, **k: {"id": id_, "lote": lote, "serie": "ZZLEA1", "tipo": "CALL", "lado": "Venda", "strike": 1,
                                    "regime": "Comum", "data_abertura": d10, "quantidade": D(q), "premio_unitario": D(2),
                                    "desfecho": None, "data_desfecho": None, "preco_encerramento_unitario": None,
                                    "resultado_tributavel": None, **k}
    fim = {"desfecho": "Recompra", "data_desfecho": d21, "preco_encerramento_unitario": D(1), "resultado_tributavel": D(99)}
    ac = lambda id_, tipo, q, p, **k: {"id": id_, "data": d21, "ativo": "ZZLE3", "tipo": tipo, "quantidade": D(q),
                                       "preco": D(p), "taxas": D(0), **k}
    dt = {"regime": "Day trade"}
    ms = movimentos([op(1, 1, 300), op(2, 1, 100, **fim), op(3, 3, 50, **dt, **{**fim, "data_desfecho": d10})],
                    [ac(1, "saldo_inicial", 100, 5), ac(2, "venda", 40, 7), ac(3, "compra", 10, 5, **dt), ac(4, "venda", 10, 6, **dt)],
                    [{"data": d10, "contrato": "WINZ99", "regime": "Day trade", "quantidade": D(3), "preco_compra": D(100),
                      "preco_venda": D(110), "resultado": D(5)}])
    assert [(m["data"], m["papel"], m["evento"], m["quantidade"], m["resultado"]) for m in ms] == [
        (d21, "ZZLEA1", "Recompra", 100, 99), (d21, "ZZLE3", "Day trade", 10, 10), (d21, "ZZLE3", "Venda", 40, 80),
        (d10, "ZZLEA1", "Abertura", 400, None), (d10, "ZZLEA1", "Day trade", 50, 99), (d10, "WINZ99", "Day trade", 3, 5)]
