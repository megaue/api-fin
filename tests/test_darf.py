"""Pagamento de DARF. O texto imita o que o pypdf extrai do comprovante do Santander, com dados fictícios.
Integração (RUN_INTEGRATION=1): dentro de uma transação que sofre ROLLBACK ao final."""
import base64
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import darf
from app.config import settings
from app.main import app
from app.nota_corretagem import NotaError
from app.painel import apurar_darf, apurar_darfs, resumo_darfs, situacao_darf

TEXTO = """Comprovante de pagamento - DARF
Conta
00.000000-0
01 - Nome da empresa / Telefone
FULANO DE TESTE
02 - Periodo de apuração
31/10/2026
03 - Número do CPF
000.000.000-00
04 - Código da receita
6015
06 - Data de vencimento
30/11/2026
07 - Valor do principal
R$ 1.234,56
08 - Valor da multa
R$ 4,07
09 - Valor dos Juros e/ou encargos DL 1025/69
R$ 12,35
10 - Valor total
R$ 1.250,98
Data e hora do pagamento
02/12/2026 10:11:12
Autenticação bancária
XXXX"""


def test_le_comprovante():
    assert darf.ler_comprovante(TEXTO) == {"competencia": "2026-10", "data_pagamento": date(2026, 12, 2),
                                           "principal": D("1234.56"), "multa": D("4.07"), "juros": D("12.35")}


@pytest.mark.parametrize("de,para,erro", [("6015", "0190", "0190"), ("1.250,98", "1.250,99", "não bate"),
                                          ("Valor do principal", "Outro", "não reconheci"), ("31/10", "31/02", "data inválida")])
def test_comprovante_recusado(de, para, erro):
    with pytest.raises(NotaError, match=erro):
        darf.ler_comprovante(TEXTO.replace(de, para))


@pytest.mark.parametrize("mes,dia", [
    ("2026-11", "2026-12-30"),  # 31/12 não tem expediente bancário
    ("2026-12", "2027-01-29"),  # fim de semana e virada do ano
    ("2024-02", "2024-03-28"),  # Sexta-Feira Santa
    ("2028-01", "2028-02-25"),  # carnaval
    ("2029-04", "2029-05-30")])  # Corpus Christi
def test_vencimento(mes, dia):
    assert darf.vencimento(mes) == date.fromisoformat(dia)


def linhas(**v):
    return [{"mes": m.replace("_", "-")[1:], "imposto_devido": D(x)} for m, x in v.items()]


def pago(mes, v, calculado=None):
    return {"mes": mes, "principal": D(v), "valor_calculado": D(calculado or v)}


def test_pagamento_quita_o_mes_e_nao_muda_o_seguinte():
    ls = linhas(m2026_11="25.15", m2026_12="40")
    d = apurar_darfs(ls, [], "2026-12", [pago("2026-11", "25.15")])
    assert (d["2026-11"]["valor"], d["2026-11"]["acumula"], d["2026-11"]["pago"]) == (0, 0, D("25.15"))
    assert d["2026-12"]["valor"] == 40 == apurar_darf(ls, [], "2026-12")["valor"]


def test_diferenca_depois_do_pagamento():
    p = [pago("2026-11", "25.15")]
    falta = apurar_darf(linhas(m2026_11="37.55"), [], "2026-11", p)
    assert (falta["valor"], falta["acumula"]) == (D("12.40"), 0)
    pouco = apurar_darfs(linhas(m2026_11="28.15", m2026_12="40"), [], "2026-12", p)  # falta < R$ 10: vai para o mês seguinte
    assert (pouco["2026-11"]["valor"], pouco["2026-11"]["acumula"], pouco["2026-12"]["valor"]) == (0, 3, 43)
    mais = apurar_darfs(linhas(m2026_11="8", m2026_12="40"), [], "2026-12", p)  # o que já foi pago não acumula de novo
    assert (mais["2026-11"]["pago_a_mais"], mais["2026-11"]["acumula"], mais["2026-12"]["valor"]) == (D("17.15"), 0, 40)


def test_situacao_e_resumo():
    ls, hoje = linhas(m2026_09="5", m2026_10="20", m2026_11="37.55", m2026_12="50"), date(2026, 12, 24)
    ps = [pago("2026-11", "25.15")]
    r = {x["mes"]: x for x in resumo_darfs(apurar_darfs(ls, [], "2026-12", ps), ps, hoje)}
    assert {m: x["situacao"] for m, x in r.items()} == {"2026-10": "vencida", "2026-11": "a_pagar", "2026-12": "andamento"}
    assert r["2026-10"]["devido"] == 25 and r["2026-10"]["calculado_antes"] is None  # inclui os R$ 5 de setembro
    assert r["2026-11"]["calculado_antes"] == D("25.15")
    assert situacao_darf(apurar_darf(ls, [], "2026-11", [pago("2026-11", "37.55")]), "2026-11", hoje) == "paga"
    assert situacao_darf(apurar_darf(ls, [], "2026-11"), "2026-11", date(2026, 12, 30)) == "a_pagar"  # no dia ainda não venceu


def test_rotas_exigem_token_e_validam():
    cli, h = TestClient(app), {"Authorization": f"Bearer {settings.painel_token}"}
    corpo = {"competencia": "2026-11", "data_pagamento": "2026-12-24", "principal": "25.15"}
    for metodo, u in (("post", "comprovante"), ("post", "pagamentos"), ("delete", "pagamentos/1"), ("get", "pagamentos/1/comprovante")):
        assert getattr(cli, metodo)(f"/painel/api/darf/{u}").status_code == 401
    assert cli.post("/painel/api/darf/comprovante", headers=h, json={"pdf_base64": base64.b64encode(b"oi").decode()}).status_code == 422
    for troca in ({"principal": "0"}, {"competencia": "2026-13"}, {"data_pagamento": "2999-01-01"}, {"data_pagamento": "2026-11-30"}):
        assert cli.post("/painel/api/darf/pagamentos", headers=h, json=corpo | troca).status_code == 422


@pytest.fixture
def conn():
    with psycopg.connect(settings.database_url) as c:
        c.execute((Path(__file__).parent.parent / "sql" / "018_darf_pagamento.sql").read_text()
                  .replace("BEGIN;", "").replace("COMMIT;", ""))
        yield c
        c.rollback()


@pytest.mark.integration
def test_registra_lista_e_exclui(conn):
    pdf = b"%PDF-1.4 teste"
    req = darf.PagamentoIn(competencia="2020-01", data_pagamento="2020-02-28", principal="25.15",
                           pdf_base64=base64.b64encode(pdf).decode())
    id_ = darf.registrar(conn, req, D("30"))["id"]
    item, = [p for p in darf.listar(conn) if p["id"] == id_]
    assert (item["mes"], item["principal"], item["valor_calculado"], item["tem_comprovante"]) == ("2020-01", D("25.15"), 30, True)
    assert darf.comprovante(conn, id_) == pdf
    with pytest.raises(HTTPException) as e, conn.transaction():
        darf.registrar(conn, req, D("30"))
    assert e.value.status_code == 409
    darf.excluir(conn, id_)
    with pytest.raises(HTTPException):
        darf.excluir(conn, id_)
