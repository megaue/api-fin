import io
import zipfile
from datetime import date
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from app import margem_dados, margem_rotas
from app.main import app
from app.margem import MargemError, parse_mt
from app.margem_import import ler_equivalencias_csv, ler_mt_zip
from app.margem_servico import (aplicar_alteracoes, calcular_conta, diferenca, escolher_data, montar_posicoes,
                                pregoes_entre, resolver_b3)
from tests.test_margem import FX, _linhas, _mt

EQ = [{"app": "LFTS11", "b3": "LFTSETF11", "valido_de": date(2026, 12, 11), "valido_ate": None}]


def test_escolher_data_ultima_anterior_sem_aviso():
    d, aviso = escolher_data([date(2026, 12, 10), date(2026, 12, 11)], date(2026, 12, 11))
    assert d == date(2026, 12, 11) and aviso is None


def test_escolher_data_defasada_gera_aviso():
    d, aviso = escolher_data([date(2026, 12, 4)], date(2026, 12, 11))
    assert d == date(2026, 12, 4) and aviso["codigo"] == "parametros_defasados"
    assert aviso["defasagem_pregoes"] == 5


def test_escolher_data_sem_parametro():
    with pytest.raises(MargemError):
        escolher_data([date(2026, 12, 12)], date(2026, 12, 11))


def test_pregoes_pula_fim_de_semana():
    assert pregoes_entre(date(2026, 12, 11), date(2026, 12, 14)) == 1


def test_equivalencia_estrita():
    assert resolver_b3("LFTS11", EQ, date(2026, 12, 11)) == "LFTSETF11"
    with pytest.raises(MargemError):
        resolver_b3("LFTS11", EQ, date(2026, 12, 10))      # ainda não vigente
    with pytest.raises(MargemError):
        resolver_b3("LFTS", EQ, date(2026, 12, 11))        # sem completar prefixo


def test_alteracoes_somam_e_zeradas_saem():
    r = aplicar_alteracoes({"A": 100, "B": -100}, [{"ticker": "b", "delta_qtd": 100}, {"ticker": "C", "delta_qtd": -5}])
    assert r == {"A": 100, "C": -5}


def test_calcular_conta_fixture_sem_estrategias():
    eq = [{"app": x["b3"], "b3": x["b3"], "valido_de": date(2026, 12, 1), "valido_ate": None} for x in FX["linhas"]]
    op = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "opcao"}
    ga = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "garantia"}
    lim = {x["b3"]: x["isin_limite"][1] for x in FX["linhas"] if x["tipo"] == "garantia"}
    r = calcular_conta(op, ga, {}, eq, _mt(), lim, date(2026, 12, 11), date(2026, 12, 11))
    assert r["estado"] == "ok" and D(r["R"]) == D(FX["esperado"]["R"]) and r["moeda"] == "BRL"
    assert {a["codigo"] for a in r["alertas"]} == {"estimativa_experimental", "liquidez_nao_modelada"}
    r2 = calcular_conta(op, ga, {}, eq, _mt(), lim, date(2026, 12, 14), date(2026, 12, 4),
                        {"codigo": "parametros_defasados"})
    assert r2["estado"] == "defasado"
    assert D(diferenca(r, r)["S"]) == 0


def test_parse_mt_ambiguos_sao_ignorados():
    linhas = _linhas()
    dup = [l for l in linhas if l.startswith("INSTRUMENT;")][0]
    partes = dup.split(";")
    partes[1] = "OUTRO-ID"
    mt, _, _ = parse_mt(linhas + [";".join(partes), "MTM;2;999;999;999;999;"], None, "2026-12-11", ambig := set())
    assert ambig
    assert all(c not in mt for c in ambig)


def test_ler_mt_zip_rejeita_membro_ausente():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("outro.csv", "x")
    with pytest.raises(MargemError):
        ler_mt_zip(b.getvalue())
    with pytest.raises(MargemError):
        ler_mt_zip(b"nao e zip")


def test_ler_mt_zip_fixture_e_hash_estavel():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("MaximumTheoreticalMargin.csv", "\n".join(_linhas()))
    a1, a2 = ler_mt_zip(b.getvalue()), ler_mt_zip(b.getvalue())
    assert a1["sha256_conteudo"] == a2["sha256_conteudo"] and a1["data_base"] == date(2026, 12, 11)


def test_equivalencias_csv_valida():
    ok = "data_base;app;b3;isin;id_instrumento_mt\n2026-12-11;LFTS11;LFTSETF11;BRLFTSCTF006;X\n"
    assert ler_equivalencias_csv(ok)[0]["b3"] == "LFTSETF11"
    with pytest.raises(MargemError):
        ler_equivalencias_csv("a;b\n1;2\n")
    with pytest.raises(MargemError):
        ler_equivalencias_csv(ok + "2026-12-11;LFTS11;OUTRO;;\n")


# ---------- rotas ----------
H = {"Authorization": "Bearer token-de-teste"}


def test_rotas_exigem_token():
    c = TestClient(app)
    assert c.get("/v1/margem/resumo").status_code == 401
    assert c.post("/v1/margem/simular", json={}).status_code == 401


def test_rotas_futuras_501():
    c = TestClient(app)
    assert c.get("/v1/margem/estrategias", headers=H).status_code == 501
    assert c.get("/v1/margem/cenarios", headers=H).status_code == 501


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def connection(self):
        return self

    def cursor(self, **kw):
        return self


class _Pool(_Ctx):
    pass


def test_simular_monkeypatch(monkeypatch):
    base = {"estado": "ok", "cobertura": {}, "hipoteses": [], "alertas": [], "R": "10.0000", "G": "50.0000",
            "L": "0.0000", "S": "40.0000", "aporte": "0.0000", "excedente": "40.0000"}
    novo = {**base, "R": "30.0000", "S": "20.0000", "excedente": "20.0000"}
    chamadas = []

    def falso(cur, data, alteracoes=None, garantias=None):
        chamadas.append(alteracoes)
        return (novo if alteracoes else base), {}, {}, date(2026, 12, 11)

    monkeypatch.setattr(margem_rotas, "_montar", falso)
    monkeypatch.setattr(margem_rotas.dados, "gravar_resultado", lambda *a, **k: "uuid-1")
    app.state.pool = app.state.write_pool = _Pool()
    r = TestClient(app).post("/v1/margem/simular", headers=H, json={
        "snapshot_id": "carteira-001", "alteracoes": [{"ticker": "BBASA164", "delta_qtd": -100}]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["id"] == "uuid-1" and j["diferenca"]["R"] == "20.0000" and j["diferenca"]["S"] == "-20.0000"
    assert j["antes"]["R"] == "10.0000" and j["depois"]["R"] == "30.0000" and j["moeda"] == "BRL"


def test_calcular_conta_mt_desatualizado_nao_bloqueia():
    """MT antigo: equivalência cadastrada depois da data-base vale; série fora do MT sai do cálculo com alerta."""
    eq = [{"app": x["b3"], "b3": x["b3"], "valido_de": date(2026, 12, 14), "valido_ate": None} for x in FX["linhas"]]
    eq.append({"app": "NOVA1", "b3": "NOVAX99", "valido_de": date(2026, 12, 14), "valido_ate": None})
    op = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "opcao"}
    op["NOVA1"] = -100
    ga = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "garantia"}
    lim = {x["b3"]: x["isin_limite"][1] for x in FX["linhas"] if x["tipo"] == "garantia"}
    r = calcular_conta(op, ga, {}, eq, _mt(), lim, date(2026, 12, 15), date(2026, 12, 11),
                       {"codigo": "parametros_defasados"})
    assert D(r["R"]) == D(FX["esperado"]["R"])
    assert [e["codigo"] for e in r["ausentes_mt"]] == ["NOVAX99"]
    assert "ausentes_no_mt" in {a["codigo"] for a in r["alertas"]}


def _conta_mt(op, eq=(), ga=None):
    lim = {x["b3"]: x["isin_limite"][1] for x in FX["linhas"] if x["tipo"] == "garantia"}
    return calcular_conta(op, ga or {}, {}, list(eq), _mt(), lim, date(2026, 12, 11), date(2026, 12, 11))


def test_sem_equivalencia_presente_no_mt_entra_no_calculo():
    op = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "opcao"}
    ga = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "garantia"}
    r = _conta_mt(op, ga=ga)
    assert D(r["R"]) == D(FX["esperado"]["R"]) and D(r["G"]) == D(FX["esperado"]["G"])
    assert r["ausentes_mt"] == [] and "ausentes_no_mt" not in {a["codigo"] for a in r["alertas"]}


def test_sem_equivalencia_ausente_do_mt_fica_fora_com_alerta():
    op = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "opcao"}
    ga = {x["b3"]: x["quantidade"] for x in FX["linhas"] if x["tipo"] == "garantia"}
    r = _conta_mt({**op, "NOVAX99": -100}, ga={**ga, "NOVA3": 100})
    assert D(r["R"]) == D(FX["esperado"]["R"]) and D(r["G"]) == D(FX["esperado"]["G"])
    alerta = next(a for a in r["alertas"] if a["codigo"] == "ausentes_no_mt")
    assert alerta["ativos"] == ["NOVA3", "NOVAX99"] and "equivalência" in alerta["mensagem"]
    assert "repetido" in alerta["mensagem"] and "não constar" not in alerta["mensagem"]


def test_equivalencia_ativa_tem_prioridade_sobre_o_proprio_codigo():
    a, b = [x["b3"] for x in FX["linhas"] if x["tipo"] == "opcao"][:2]   # os dois existem no MT
    e = {"app": a, "b3": b, "valido_de": date(2026, 12, 11), "valido_ate": None}
    assert [o["codigo"] for o in _conta_mt({a: -100}, [e])["opcoes"]] == [b]
    vencida = {**e, "valido_de": date(2026, 12, 1), "valido_ate": date(2026, 12, 10)}
    assert [o["codigo"] for o in _conta_mt({a: -100}, [vencida])["opcoes"]] == [a]


def test_equivalencia_ambigua_continua_erro():
    a, b = [x["b3"] for x in FX["linhas"] if x["tipo"] == "opcao"][:2]
    eq = [{"app": a, "b3": c, "valido_de": date(2026, 12, 11), "valido_ate": None} for c in (a, b)]
    with pytest.raises(MargemError, match="ambígua"):
        _conta_mt({a: -100}, eq)


# ---------- reimportação do mesmo arquivo ----------
class _Banco(_Ctx):
    """Conexão/cursor falsos: guarda os códigos de uma importação que já existe (id 7)."""

    def __init__(self, codigos):
        self.codigos, self.sql, self.conexoes = list(codigos), [], 0

    def connection(self):
        self.conexoes += 1
        return self

    def execute(self, sql, params=()):
        self.sql.append(sql)
        self.r = []
        if sql.startswith("SELECT id FROM cotacoes.margem_importacao"):
            self.r = [{"id": 7}]
        elif sql.startswith("SELECT codigo"):
            self.r = [{"codigo": c} for c in self.codigos]
        elif sql.startswith("DELETE FROM cotacoes.margem_instrumento"):
            assert params == (7,)
            self.codigos = []

    def executemany(self, sql, linhas):
        assert sql.startswith("INSERT INTO cotacoes.margem_instrumento")
        self.sql.append(sql)
        self.codigos += [linha[1] for linha in linhas]

    def fetchone(self):
        return self.r[0] if self.r else None

    def fetchall(self):
        return self.r


def _zip_mt_repetido():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("MaximumTheoreticalMargin.csv", "\n".join([
            "2026-12-22;maximumTheoreticalMargin;1",
            "INSTRUMENT;1;8;BVMF;10;PETR4", "MTM;2;1;2;3;3;",
            "INSTRUMENT;2;8;BVMF;50,83;SUZB3", "MTM;2;;;40,66;40,66;",
            "INSTRUMENT;3;8;BVMF;50,09;SUZB3", "MTM;2;40,07;62,61;;;",
            "INSTRUMENT;4;8;BVMF;1;LFT", "MTM;2;;;1;1;",
            "INSTRUMENT;5;8;BVMF;2;LFT", "MTM;2;;;2;2;"]))
    return b.getvalue()


def test_reimportacao_regrava_quando_faltam_codigos(caplog):
    banco = _Banco(["PETR4"])
    with caplog.at_level("INFO", logger="margem"):
        r = margem_rotas.importar_mt_bytes(banco, _zip_mt_repetido())
    assert sorted(banco.codigos) == ["PETR4", "SUZB3"] and banco.conexoes == 1
    assert r["importacao_id"] == 7 and r["nova"] is False
    assert (r["juntados"], r["ambiguos_ignorados"], r["regravados"]) == (1, 1, 2)
    assert "juntados=1 descartados=1 regravados=2" in caplog.text


def test_reimportacao_completa_nao_regrava():
    banco = _Banco(["PETR4", "SUZB3"])
    r = margem_rotas.importar_mt_bytes(banco, _zip_mt_repetido())
    assert r["regravados"] == 0 and sorted(banco.codigos) == ["PETR4", "SUZB3"]
    assert not any("margem_instrumento" in s and not s.startswith("SELECT") for s in banco.sql)


def test_importacao_nova_grava_uma_vez(monkeypatch):
    banco = _Banco([])
    monkeypatch.setattr(margem_dados, "importar", lambda *a: (7, True))
    r = margem_rotas.importar_mt_bytes(banco, _zip_mt_repetido())
    assert r["nova"] is True and r["regravados"] == 0 and sorted(banco.codigos) == ["PETR4", "SUZB3"]
