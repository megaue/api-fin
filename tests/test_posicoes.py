from datetime import date
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.posicoes import exposicao_ativos, posicao_acoes, projecao_rf, resumo_rf, rf_por_mes


def L(i, d, t, q, p, tx=0, canc=None, ativo="PETR4"):
    return {"id": i, "data": date.fromisoformat(d), "ativo": ativo, "tipo": t, "quantidade": D(q), "preco": D(p),
            "taxas": D(tx), "cancelado_em": canc}


def test_preco_medio_e_realizado():
    p = posicao_acoes([L(1, "2026-01-01", "saldo_inicial", 100, 10), L(2, "2026-01-02", "compra", 100, 20),
                       L(3, "2026-01-03", "venda", 50, 30, 5)])["PETR4"]
    assert p["quantidade"] == 150 and p["preco_medio"] == 15
    assert p["realizado"] == D(50) * 15 - 5


def test_venda_acima_da_posicao_e_cancelado_ignorado():
    with pytest.raises(ValueError):
        posicao_acoes([L(1, "2026-01-01", "compra", 100, 10), L(2, "2026-01-02", "venda", 200, 10)])
    p = posicao_acoes([L(1, "2026-01-01", "compra", 100, 10), L(2, "2026-01-02", "compra", 100, 99, canc=1)])
    assert p["PETR4"]["quantidade"] == 100


def test_rf_resumo():
    t = [{"id": 1, "nome": "CDB"}]
    ls = [{"titulo_id": 1, "tipo": "aporte", "valor_bruto": D(1000), "ir_iof": D(0)},
          {"titulo_id": 1, "tipo": "ganho", "valor_bruto": D(100), "ir_iof": D(15)},
          {"titulo_id": 1, "tipo": "resgate", "valor_bruto": D(200), "ir_iof": D(0)},
          {"titulo_id": 1, "tipo": "ganho", "valor_bruto": D(999), "ir_iof": D(0), "cancelado_em": 1}]
    r = resumo_rf(t, ls)[0]
    assert r["saldo"] == 900 and r["rentabilidade_bruta_pct"] == 10 and r["ganhos_liquidos"] == 85


def rf(d, t, v, ir=0, tid=1, canc=None):
    return {"titulo_id": tid, "data": date.fromisoformat(d), "tipo": t, "valor_bruto": D(v), "ir_iof": D(ir),
            "cancelado_em": canc}


def test_rf_por_mes_liquido_sem_cancelados():
    ls = [rf("2026-12-10", "ganho", 50, 5), rf("2026-11-01", "aporte", 1000), rf("2026-11-30", "ganho", 20),
          rf("2026-12-12", "resgate", 300, 4), rf("2026-12-13", "ganho", 999, canc=1)]
    assert rf_por_mes(ls) == [{"mes": "2026-11", "liquido": 20}, {"mes": "2026-12", "liquido": 41}]


def test_projecao_rf_pelo_ritmo_dos_ganhos():
    t = [{"id": 1, "nome": "LFTS11", "ativo": True}]
    # 1000 por 30 dias rendeu 30: 0,1% ao dia; o saldo passa a 1030, mais 970 aportados depois do último ganho = 2000
    ls = [rf("2026-11-01", "aporte", 1000), rf("2026-12-01", "ganho", 30), rf("2026-12-05", "aporte", 970)]
    r = projecao_rf(t, ls, date(2026, 12, 24))
    assert r == {"por_dia": D("2"), "ate_fim_mes": D("60"), "sem_projecao": []}  # 30 dias, de 01 a 31/12


def test_projecao_rf_sem_historico_ou_encerrado():
    t = [{"id": 1, "nome": "Novo", "ativo": True}, {"id": 2, "nome": "Resgatado", "ativo": True},
         {"id": 3, "nome": "Curto", "ativo": True}]
    ls = [rf("2026-12-01", "aporte", 1000), rf("2026-10-01", "aporte", 100, tid=2), rf("2026-11-01", "ganho", 1, tid=2),
          rf("2026-11-02", "resgate", 101, tid=2), rf("2026-12-01", "aporte", 100, tid=3), rf("2026-12-02", "ganho", 5, tid=3)]
    r = projecao_rf(t, ls, date(2026, 12, 24))
    assert r == {"por_dia": 0, "ate_fim_mes": 0, "sem_projecao": ["Novo", "Curto"]}


def c(a, q, k, v="2026-12-18"):
    return {"ativo": a, "qtd": D(q), "strike": D(k), "vencimento": date.fromisoformat(v)}


def test_exposicao_comprometidas_livres_descobertas():
    r = exposicao_ativos({"PETR4": D(500)}, [c("PETR4", 300, 40)], [], [])["PETR4"]
    assert (r["comprometidas"], r["livres"], r["descobertas"]) == (300, 200, 0)
    r = exposicao_ativos({"PETR4": D(100)}, [c("PETR4", 300, 40)], [], [])["PETR4"]
    assert (r["comprometidas"], r["livres"], r["descobertas"]) == (100, 0, 200)


def test_call_comprada_protege_excedente():
    r = exposicao_ativos({}, [c("VALE3", 100, 70)], [c("VALE3", 100, 65)], [])["VALE3"]
    assert r["protegidas_por_call_comprada"] == 100 and r["descobertas"] == 0
    r = exposicao_ativos({}, [c("VALE3", 100, 70)], [c("VALE3", 100, 75)], [])["VALE3"]
    assert r["descobertas"] == 100  # strike maior não protege


def test_notional_puts():
    r = exposicao_ativos({}, [], [], [{"ativo": "PETR4", "qtd": D(200), "strike": D(30), "premio": D(1)}])["PETR4"]
    assert r["notional_puts"] == 6000 and r["preco_medio_efetivo_puts"] == 29


def test_rotas_exigem_token():
    cli = TestClient(app)
    for m, u in [("get", "/painel/api/posicoes"), ("get", "/painel/api/exposicao"),
                 ("post", "/painel/api/lancamentos/acoes"), ("get", "/painel/api/lancamentos/rf"),
                 ("post", "/painel/api/lancamentos/opcoes"), ("get", "/painel/api/lancamentos/opcoes"),
                 ("post", "/painel/api/lancamentos/opcoes/1/encerramento")]:
        assert getattr(cli, m)(u).status_code == 401


def test_validacao_de_corpo():
    cli = TestClient(app, headers={"Authorization": "Bearer painel-teste"})
    r = cli.post("/painel/api/lancamentos/acoes", json={"data": "2026-01-01", "ativo": "PETR4", "tipo": "x",
                                                         "quantidade": 1, "preco": 1})
    assert r.status_code == 422


def test_calcular_alavancagem():
    from decimal import Decimal as D
    from app.posicoes import calcular_alavancagem
    r = calcular_alavancagem({"AAA3": D(100), "BBB3": D(5)}, {}, D("500"), D("2000"))
    assert r["status"] == "alavancado" and r["ativos_sem_cotacao"] == ["AAA3", "BBB3"]
    assert r["capital_disponivel"] == D("500.00") and r["diferenca"] == D("-1500.00")
    assert calcular_alavancagem({}, {}, D("1000"), D("0"))["status"] == "sem_puts"
    assert calcular_alavancagem({}, {}, D("1000"), D("500"))["status"] == "ok"
    assert calcular_alavancagem({}, {}, D("1000"), D("900"))["status"] == "atencao"


def test_preco_medio_ajustado():
    from decimal import Decimal as D
    from app.posicoes import preco_medio_ajustado
    assert preco_medio_ajustado(D("1000"), D("100"), D("150")) == D("8.5")      # ganho reduz o PM
    assert preco_medio_ajustado(D("1000"), D("100"), D("-50")) == D("10.5")     # perda aumenta o PM
    assert preco_medio_ajustado(D("0"), D("0"), D("10")) is None


def test_resultado_opcoes_por_ativo_infere_pela_raiz():
    from decimal import Decimal
    from app.posicoes import resultado_opcoes_por_ativo
    linhas = [{"serie": "CMIGA113", "ativo_objeto": None, "resultado": Decimal("126")},
              {"serie": "CMIGL122", "ativo_objeto": None, "resultado": Decimal("48")},
              {"serie": "PETRM419", "ativo_objeto": None, "resultado": Decimal("80")},
              {"serie": "XXXXA1", "ativo_objeto": None, "resultado": Decimal("5")},
              {"serie": "VALEA1", "ativo_objeto": "VALE3", "resultado": Decimal("-10")}]
    r = resultado_opcoes_por_ativo(linhas, {"CMIG3", "CMIG4", "PETR4", "VALE3"}, {"CMIG4"}, {"PETR": "PETR4"})
    assert r == {"CMIG4": Decimal("174"), "PETR4": Decimal("80"), "VALE3": Decimal("-10")}


def test_opcoes_validacao_no_painel():
    cli = TestClient(app, headers={"Authorization": "Bearer painel-teste"})
    r = cli.post("/painel/api/lancamentos/opcoes", json={"data_abertura": "2026-01-01", "serie": "PETRA1",
                                                          "tipo": "X", "quantidade": 1, "premio_unitario": 1})
    assert r.status_code == 422
    r = cli.post("/painel/api/lancamentos/opcoes/1/encerramento", json={"desfecho": "Recompra", "data_desfecho": "2026-01-02",
                                                                         "taxas_totais": 0})
    assert r.status_code == 422  # falta idempotency-key / preço


def test_equivalencia_manual_normaliza_e_valida():
    from app.posicoes import EquivalenciaIn
    e = EquivalenciaIn(app=" valea601 ", id_mt=" 123 ")
    assert e.app == "VALEA601" and e.b3 is None and e.id_mt == "123"
    with pytest.raises(ValueError):
        EquivalenciaIn(app="VALEA601", id_mt="")


def test_exclusao_exige_token_e_tipo_valido():
    assert TestClient(app).delete("/painel/api/lancamentos/acoes/1").status_code == 401
    cli = TestClient(app, headers={"Authorization": "Bearer painel-teste"})
    assert cli.delete("/painel/api/lancamentos/xyz/1").status_code == 422


def test_bloqueio_exclusao_opcao():
    from app.posicoes import bloqueio_exclusao_opcao as b
    livre = {"lote_origem_id": None, "desfecho": None, "estrategia_id": None}
    assert b(livre, False, False, False) is None
    assert "original" in b({**livre, "lote_origem_id": 7}, False, False, False)
    assert "saída" in b({**livre, "desfecho": "Recompra"}, False, False, False)
    assert "saída" in b(livre, True, False, False) and "saída" in b(livre, False, True, False)
    assert "estratégia" in b({**livre, "estrategia_id": 3}, False, False, False)
    assert "estratégia" in b(livre, False, False, True)


def test_problema_equivalencia_opcao_ligada_a_acao():
    from app.posicoes import problema_equivalencia as p
    assert "BBDC4" in p("BBDCA143", "BBDC4")
    assert p("BBDCA143", None) is None and p("BBDCA143", "BBDCA143") is None
    assert p("PETR4", "PETR4") is None and p("LFTS11", "LFTSETF11") is None
    assert p("bbsea374", "bbse3") is not None


def test_rotas_de_equivalencia_exigem_token():
    cli = TestClient(app)
    for m, u in [("get", "/painel/api/margem/equivalencias"), ("put", "/painel/api/margem/equivalencias/1"),
                 ("delete", "/painel/api/margem/equivalencias/1")]:
        assert getattr(cli, m)(u).status_code == 401


def test_upload_mt_painel_exige_token():
    assert TestClient(app).post("/painel/api/margem/importacoes/mt", content=b"x").status_code == 401


def test_day_trade_nao_altera_posicao_nem_pm():
    base = [L(1, "2026-01-01", "compra", 100, 10)]
    dt = {**L(2, "2026-01-02", "compra", 50, 99), "regime": "Day trade"}
    dv = {**L(3, "2026-01-02", "venda", 50, 100), "regime": "Day trade"}
    p = posicao_acoes([*base, dt, dv])["PETR4"]
    assert p["quantidade"] == 100 and p["preco_medio"] == 10 and p["realizado"] == 0


def test_acao_in_regime():
    import pytest
    from pydantic import ValidationError
    from app.posicoes import AcaoIn
    AcaoIn(data="2026-01-02", ativo="petr4", tipo="venda", quantidade=1, preco=1, regime="Day trade")
    with pytest.raises(ValidationError):
        AcaoIn(data="2026-01-02", ativo="PETR4", tipo="saldo_inicial", quantidade=1, preco=1, regime="Day trade")
    with pytest.raises(ValidationError):
        AcaoIn(data="2026-01-02", ativo="PETR4", tipo="venda", quantidade=1, preco=1, regime="Day trade",
               exercicio_opcao=True)


def test_resultado_ajustado():
    from decimal import Decimal as D
    from app.posicoes import resultado_ajustado
    assert resultado_ajustado(D("-2628"), D("60"), D("119.05"), D("11658")) == (D("-2448.95"), D("-2448.95") / D("11658") * 100)
    assert resultado_ajustado(None, D("10"), D("5"), D("100")) == (None, None)
    assert resultado_ajustado(D("10"), D("0"), D("0"), D("0")) == (D("10"), None)


def test_rota_posicoes_aponta_para_posicoes():
    from app.posicoes import posicoes, router
    rotas = [r for r in router.routes if r.path.endswith("/posicoes") and "GET" in r.methods]
    assert [r.endpoint for r in rotas] == [posicoes]


class _PoolFalso:
    def connection(self):
        from unittest.mock import MagicMock
        return MagicMock()


def test_pendentes_nao_lista_o_que_o_mt_resolve(monkeypatch):
    from datetime import timedelta
    from app import margem_dados as dados
    hoje = date.today()
    ontem, amanha = hoje - timedelta(days=1), hoje + timedelta(days=1)

    def eq(cod, b3, de=ontem):
        return {"app": cod, "b3": b3, "valido_de": de, "valido_ate": None}

    equiv = [eq("FUTUA10", "FUTUA10", amanha), eq("FUTUA20", "FUTUA20", amanha), eq("AMBIA10", "AMBIA10"),
             eq("AMBIA10", "AMBIA11"), eq("BBDCA143", "BBDC4"), eq("OKAYA10", "OKAYA10")]
    series = ["VALEA593", "FORAA10", "FUTUA10", "FUTUA20", "AMBIA10", "BBDCA143", "OKAYA10"]
    no_mt = {"VALEA593": "1", "FUTUA10": "2", "AMBIA10": "3", "BBDCA143": "4", "GARA3": "5"}
    usadas = []

    def ids(cur, data, codigos):
        usadas.append(data)
        return {c: i for c, i in no_mt.items() if c in codigos}

    monkeypatch.setattr(dados, "carregar_equivalencias", lambda cur: equiv)
    monkeypatch.setattr(dados, "carregar_opcoes", lambda cur: ({s: -100 for s in series}, {}))
    monkeypatch.setattr(dados, "carregar_garantias", lambda cur, conta, d: {"GARA3": 100, "GARB3": 100})
    monkeypatch.setattr(dados, "datas_mt", lambda cur: [ontem, amanha])
    monkeypatch.setattr(dados, "ids_mt", ids)
    monkeypatch.setattr(app.state, "pool", _PoolFalso(), raising=False)
    r = TestClient(app, headers={"Authorization": "Bearer painel-teste"}).get(
        "/painel/api/margem/equivalencias/pendentes")
    assert r.status_code == 200, r.text
    itens = {i["app"]: i for i in r.json()["itens"]}
    assert set(itens) == {"FORAA10", "FUTUA20", "AMBIA10", "BBDCA143", "GARB3"}
    assert itens["AMBIA10"]["sugestao_id_mt"] == "3" and itens["FORAA10"]["sugestao_id_mt"] is None
    assert usadas == [ontem]          # mesmo MT do cálculo: ignora data-base futura


@pytest.mark.parametrize("erro,nivel", [("http", "WARNING"), ("outro", "ERROR")])
def test_margem_indisponivel_e_registrada_no_log(monkeypatch, erro, nivel):
    import logging
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app import margem_rotas
    from app.posicoes import _margem_exposicao

    def falha(cur, data):
        raise HTTPException(503, "motivo-x") if erro == "http" else RuntimeError("falhou")

    regs = []
    h = logging.Handler()
    h.emit = regs.append
    lg = logging.getLogger("margem")
    lg.addHandler(h)
    monkeypatch.setattr(margem_rotas, "_montar", falha)
    try:
        r = _margem_exposicao(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=_PoolFalso()))))
    finally:
        lg.removeHandler(h)
    assert r["disponivel"] is False and [x.levelname for x in regs] == [nivel]
    assert ("motivo-x" in regs[0].getMessage()) if erro == "http" else regs[0].exc_info
