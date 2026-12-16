"""Encerramento de lotes. Unit: validações/auth. Integração (RUN_INTEGRATION=1): tudo dentro de uma transação
que sofre ROLLBACK ao final (aplica sql/006 dentro dela); nada é gravado de fato."""
from decimal import Decimal as D
from pathlib import Path

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import settings
from app.encerramento import EncerramentoIn, encerrar
from app.main import app

H = {"Authorization": f"Bearer {settings.api_token}", "Idempotency-Key": "k1"}
BASE = {"desfecho": "Recompra", "data_desfecho": "2026-12-10", "preco_encerramento_unitario": "0.03",
        "taxas_totais": "0"}


def req(**mut):
    return EncerramentoIn(**{**BASE, **mut})


# ---------- unit ----------
def test_exige_token_e_chave():
    with TestClient(app) as c:
        assert c.post("/v1/opcoes/operacoes/1/encerramento", json=BASE).status_code == 401
        assert c.post("/v1/opcoes/operacoes/1/encerramento", json=BASE,
                      headers={"Authorization": H["Authorization"]}).status_code == 422


@pytest.mark.parametrize("mut", [
    {"preco_encerramento_unitario": None},                                  # recompra sem preço
    {"desfecho": "Vencimento"},                                             # preço em vencimento
    {"desfecho": "Exercício", "preco_encerramento_unitario": None},         # exercício sem strike
    {"strike": "10"},                                                       # strike fora do exercício
    {"taxas_totais": None},                                                 # sem taxas
    {"taxas_encerramento": "1"},                                            # as duas formas
    {"taxas_abertura": "1"},                                                # abertura com taxas_totais
    {"quantidade": "0"}, {"taxas_totais": "-1"}])
def test_validacoes_422(mut):
    with pytest.raises(ValidationError):
        req(**mut)


def test_taxa_zero_confirmada_vale():
    assert req(taxas_totais="0").taxas_totais == 0


# ---------- integração (rollback) ----------
@pytest.fixture
def conn():
    with psycopg.connect(settings.database_url) as c:
        c.execute((Path(__file__).parent.parent / "sql" / "006_encerramento_opcao.sql").read_text())
        yield c
        c.rollback()


def novo(conn, lado="Venda", tipo="CALL", qtd=100, taxas=None, serie="ZZTST1"):
    return conn.execute(
        "INSERT INTO cotacoes.operacao_opcao (lado,data_abertura,serie,tipo,regime,quantidade,premio_unitario,taxas_totais) "
        "VALUES (%s,'2026-12-01',%s,%s,'Comum',%s,0.12,%s) RETURNING id",
        (lado, serie, tipo, qtd, taxas)).fetchone()[0]


@pytest.mark.integration
def test_lote7_recompra_total_63(conn):
    r = encerrar(conn, novo(conn, qtd=700, serie="ZZ7"), req(), "t-7")
    assert r["resultado_tributavel"] == D("63.00") and r["conferencia"] == "OK" and r["saldo_aberto"] is None


@pytest.mark.integration
def test_total_preserva_entrada_e_replay(conn):
    i = novo(conn)
    r = encerrar(conn, i, req(taxas_totais="2.5"), "a")
    assert (r["quantidade"], r["premio_unitario"], r["resultado_tributavel"]) == (100, D("0.12"), D("6.50"))
    assert encerrar(conn, i, req(taxas_totais="2.5"), "a")["repetida"] is True
    with pytest.raises(HTTPException) as e:
        encerrar(conn, i, req(taxas_totais="9"), "a")
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        encerrar(conn, i, req(), "outra")                       # já encerrado
    assert e.value.status_code == 409


@pytest.mark.integration
def test_parcial_rateia_e_saldo(conn):
    i = novo(conn, qtd=100, taxas="3.00")
    r = encerrar(conn, i, req(quantidade="40", taxas_totais=None, taxas_encerramento="1.00"), "p1")
    assert r["quantidade"] == 40 and r["taxas_totais"] == D("2.20")          # 1.20 abertura + 1.00
    assert r["saldo_aberto"]["quantidade"] == 60 and r["saldo_aberto"]["taxas_totais"] == D("1.80")
    assert r["lote_origem_id"] == i
    # parcial de mesmo tamanho do saldo restante: não pode conflitar na chave única
    r2 = encerrar(conn, i, req(quantidade="30", taxas_totais=None, taxas_encerramento="0"), "p2")
    r3 = encerrar(conn, i, req(quantidade="30", taxas_totais=None, taxas_encerramento="0"), "p3")
    assert r3["saldo_aberto"] is None and r2["id"] != r3["id"]
    tot = conn.execute("SELECT sum(quantidade), sum(taxas_totais) FROM cotacoes.operacao_opcao "
                       "WHERE id=%s OR lote_origem_id=%s", (i, i)).fetchone()
    assert tot == (100, D("4.00"))                                          # 3 abertura + 1 encerramento


@pytest.mark.integration
def test_parcial_excede_saldo_e_exige_taxas(conn):
    i = novo(conn)
    with pytest.raises(HTTPException) as e:
        encerrar(conn, i, req(quantidade="101"), "x")
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        encerrar(conn, i, req(quantidade="10"), "y")                          # taxas_totais em parcial
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        encerrar(conn, i, req(quantidade="10", taxas_totais=None, taxas_encerramento="1"), "z")  # abertura NULL
    assert e.value.status_code == 422


@pytest.mark.integration
def test_lado_e_inexistente(conn):
    with pytest.raises(HTTPException) as e:
        encerrar(conn, novo(conn, lado="Compra"), req(), "l")
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        encerrar(conn, 999999999, req(), "n")
    assert e.value.status_code == 404


@pytest.mark.integration
def test_exercicio_call_vendida_exige_custo_fiscal(conn):
    i = novo(conn)
    ex = dict(desfecho="Exercício", preco_encerramento_unitario=None, strike="10")
    with pytest.raises(HTTPException) as e:
        encerrar(conn, i, req(**ex), "e1")
    assert e.value.status_code == 422
    r = encerrar(conn, i, req(**ex, custo_fiscal_acoes="500"), "e2")
    assert r["resultado_tributavel"] == D("100") * D("10.12") - D("500")


@pytest.mark.integration
def test_estrategia_desmonta_uma_perna_por_vez(conn):
    a, b = novo(conn, serie="ZZA"), novo(conn, serie="ZZB")
    eid = conn.execute("INSERT INTO cotacoes.estrategia_opcao (nome,ativo_objeto,data_entrada,vencimento) "
                       "VALUES ('t','ZZ','2026-12-01','2026-12-18') RETURNING id").fetchone()[0]
    conn.execute("UPDATE cotacoes.operacao_opcao SET estrategia_id=%s WHERE id = ANY(%s)", (eid, [a, b]))
    sit = lambda: conn.execute("SELECT situacao FROM cotacoes.vw_estrategia_opcao WHERE id=%s", (eid,)).fetchone()[0]
    assert sit() == "Em aberto"
    encerrar(conn, a, req(), "s1")
    assert sit() == "Desmontada parcialmente"
    encerrar(conn, b, req(), "s2")
    assert sit() == "Encerrada"
    # estrategia_id permanece nas linhas (histórico)
    assert conn.execute("SELECT count(*) FROM cotacoes.operacao_opcao WHERE estrategia_id=%s", (eid,)).fetchone()[0] == 2


@pytest.mark.integration
def test_resultado_da_estrategia_soma_pernas(conn):
    conn.execute((Path(__file__).parent.parent / "sql" / "011_estrategia_resultado.sql").read_text())
    a, b = novo(conn, serie="ZZRA"), novo(conn, lado="Compra", serie="ZZRB")
    eid = conn.execute("INSERT INTO cotacoes.estrategia_opcao (nome,ativo_objeto,data_entrada,vencimento) "
                       "VALUES ('r','ZZ','2026-12-01','2026-12-18') RETURNING id").fetchone()[0]
    conn.execute("UPDATE cotacoes.operacao_opcao SET estrategia_id=%s WHERE id = ANY(%s)", (eid, [a, b]))
    res = lambda: conn.execute("SELECT resultado_realizado, pernas_abertas, pernas_encerradas, parcial "
                               "FROM cotacoes.vw_estrategia_resultado WHERE estrategia_id=%s", (eid,)).fetchone()
    assert res() == (D("0.00"), 2, 0, True)
    encerrar(conn, a, req(), "r1")                       # Venda 0,12 recomprada a 0,03 → +9,00
    assert res() == (D("9.00"), 1, 1, True)
    encerrar(conn, b, req(desfecho="Venda", preco_encerramento_unitario="0.02"), "r2")   # Compra 0,12 vendida a 0,02 → −10,00
    assert res() == (D("-1.00"), 0, 2, False)
