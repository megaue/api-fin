"""Nota de negociação em PDF. Os textos imitam o que o pypdf extrai da nota da Clear, com dados fictícios.
Integração (RUN_INTEGRATION=1): dentro de uma transação que sofre ROLLBACK ao final."""
import base64
import io
from decimal import Decimal as D
from pathlib import Path

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from pypdf import PdfWriter

from app import nota_corretagem as nc
from app.config import settings
from app.main import app
from app.nota_importacao import ImportarIn, NotaIn, alocar, historico, importar, irrf_retido, previa, sugerir_codigo

BOVA = ["1-BOVESPA VOPCAO DE VENDA12/26ZZOVX161W4                   CI 161,00 ZZOVE D# 100 0,28 28,00C",
        "1-BOVESPA COPCAO DE VENDA12/26ZZOVX161W4                   CI 161,00 ZZOVE D 100 0,13 13,00D"]
COMUNS = ["1-BOVESPA COPCAO DE COMPRA01/27ZZLEA601                   ON 58,39 ZZLEE 100 0,51 51,00D",
          "1-BOVESPA VOPCAO DE COMPRA01/27ZZLEA593                   ON 59,39 ZZLEE 100 0,31 31,00C"]


def paginas(linhas, operacoes, liquido, dc="C", numero="123", irrf="0,15", irrf_op="0,00"):
    leiaute = f"""        Nr. nota          Folha         Data pregão
              {numero}              1        21/12/2026
     CORRETORA TESTE CTVM S/A
     C.N.P.J: 11.222.333/0001-44           Carta Patente:
Valor das operações                         {operacoes}     Taxa A.N.A.           0,00
   Valor líquido das operações      1,00     C
   Taxa de liquidação         0,03    D
   Taxa de Registro           0,08
   Emolumentos                0,04    D
IRRF Day Trade: Base R$ 15,00 Projeção R$ {irrf}
   I.R.R.F. s/ operações, base R$17,00       {irrf_op}
   Líquido para 22/12/2026           {liquido}     {dc}"""
    return [("\n".join(linhas), leiaute)]


@pytest.fixture
def nota(monkeypatch):
    def usar(*a, **k):
        monkeypatch.setattr(nc, "_paginas", lambda pdf, senha: paginas(*a, **k))
        return nc.ler_notas(b"")[0]
    return usar


# ---------- leitura ----------
def test_le_cabecalho_custos_e_negocios(nota):
    n = nota(BOVA + COMUNS, "123,00", "5,30", dc="D")
    assert (n["numero"], str(n["data_pregao"]), n["corretora_cnpj"]) == ("123", "2026-12-21", "11.222.333/0001-44")
    assert (n["taxas"], n["irrf_day_trade"], n["valor_liquido"]) == (D("0.15"), D("0.15"), D("-5.30"))
    assert n["avisos"] == []
    a = n["negocios"][2]
    assert (a["cv"], a["serie"], a["tipo"], a["strike"], a["day_trade"]) == ("C", "ZZLEA601", "CALL", D("58.39"), False)


def test_custos_que_nao_fecham_geram_aviso(nota):
    assert "custos" in nota(BOVA, "41,00", "10,00")["avisos"][0]


def test_soma_diferente_ou_linha_estranha_impede_importar(nota):
    with pytest.raises(nc.NotaError, match="não bate"):
        nota(BOVA, "99,00", "14,70")
    with pytest.raises(nc.NotaError, match="não reconhecido"):
        nota(BOVA + ["1-BOVESPA VOPCAO DE VENDA12/26 ilegível"], "41,00", "14,70")


@pytest.mark.parametrize("resto,esperado", [("D#", True), ("D", True), ("ED", False), ("FM", False), ("", False)])
def test_marca_de_day_trade(resto, esperado):
    l = f"1-BOVESPA VOPCAO DE VENDA12/26ZZOVX161                   CI 161,00 ZZOVE {resto} 100 0,28 28,00C"
    assert nc.ler_negocios(l)[0]["day_trade"] is esperado


def _pdf(senha=None):
    w = PdfWriter()
    w.add_blank_page(100, 100)
    if senha:
        w.encrypt(senha, algorithm="AES-256")
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


def test_senha():
    with pytest.raises(nc.NotaError, match="informe a senha"):
        nc.ler_notas(_pdf("abc"))
    with pytest.raises(nc.NotaError, match="senha incorreta"):
        nc.ler_notas(_pdf("abc"), "errada")
    with pytest.raises(nc.NotaError, match="não tem texto"):  # abriu
        nc.ler_notas(_pdf("abc"), "abc")
    with pytest.raises(nc.NotaError, match="não foi possível ler"):
        nc.ler_notas(b"isto nao e pdf")


# ---------- agrupamento ----------
def test_abertura_e_fechamento_na_mesma_nota_viram_day_trade(nota):
    ops, fora, _, avisos = nc.agrupar(nota(BOVA + COMUNS, "123,00", "5,30", dc="D"))
    assert fora == [] and avisos == []
    assert [(o["serie"], o["regime"], o["lado"]) for o in ops] == [
        ("ZZOVX161W4", "Day trade", "Venda"), ("ZZLEA601", "Comum", "Compra"), ("ZZLEA593", "Comum", "Venda")]
    assert (ops[0]["preco"], ops[0]["preco_saida"]) == (D("0.28"), D("0.13"))
    assert sum(o["taxas"] for o in ops) == D("0.15")


def test_sobra_do_day_trade_vira_operacao_comum(nota):
    ops, _, _, avisos = nc.agrupar(nota(BOVA + [
        "1-BOVESPA VOPCAO DE VENDA12/26ZZOVX161W4                   CI 161,00 ZZOVE 200 0,40 80,00C"], "121,00", "94,70"))
    assert avisos == []
    assert [(o["regime"], o["quantidade"], o["preco"]) for o in ops] == [("Day trade", 100, D("0.28")),
                                                                        ("Comum", 200, D("0.40"))]


def test_negocios_do_mesmo_lado_usam_preco_medio_e_termo_fica_de_fora(nota):
    ops, fora, *_ = nc.agrupar(nota([
        COMUNS[1], "1-BOVESPA VOPCAO DE COMPRA01/27ZZLEA593                   ON 59,39 ZZLEE 300 0,35 105,00C",
        "1-BOVESPA CTERMO ZZLE          ON NM 100 60,00 6.000,00D"], "6.136,00", "5.864,15", dc="D"))
    assert [(o["quantidade"], o["preco"]) for o in ops] == [(400, D("0.34"))]
    assert fora[0]["mercado"] == "TERMO" and ops[0]["taxas"] < D("0.01")  # quase toda a taxa é do termo


def test_ratear_e_alocar():
    assert nc.ratear(D("0.10"), [D(1), D(1), D(1)]) == [D("0.04"), D("0.03"), D("0.03")]
    lotes = [{"id": 1, "quantidade": D(100)}, {"id": 2, "quantidade": D(100)}]
    assert alocar(D(150), lotes) == [{"lote_id": 1, "quantidade": 100}, {"lote_id": 2, "quantidade": 50}]
    assert alocar(D(250), lotes)[-1] == {"lote_id": None, "quantidade": 50}


@pytest.mark.parametrize("titulo,esperado", [
    ("VALE ON NM", ("VALE ON", False)), ("PETROBRAS PN N2 D#", ("PETROBRAS PN", True)),
    ("ITAUSA PN ED N1", ("ITAUSA PN", False)), ("FII ZZ XPML11 CI D", ("FII ZZ XPML11 CI", True)),
    ("BOVA11 #", ("BOVA11", False))])
def test_nome_do_papel(titulo, esperado):
    assert nc.titulo_acao(titulo) == esperado


def test_codigo_da_acao():
    ativos = [{"codigo": "BBAS3", "nome": "Brasil ON NM"}, {"codigo": "CPFE3", "nome": "Cpfl Energia ON NM"},
              {"codigo": "VALE3", "nome": None}]
    s = lambda p, l={}: sugerir_codigo(p, l, ativos)
    assert (s("BRASIL ON"), s("CPFL ENERGIA ON"), s("VALE ON")) == ("BBAS3", "CPFE3", "VALE3")
    assert s("GERDAU PN") is None                       # GERD4 não existe no cadastro
    assert s("GERDAU PN", {"GERDAU PN": "GGBR4"}) == "GGBR4" and s("BOVA11") == "BOVA11"
    assert s("ZINVEST ZZTS F11") == "ZZTS11"             # ETF: código escrito no nome


@pytest.mark.parametrize("serie,mes,dia", [("CPFEA439", "01/27", "2027-01-15"), ("ZZOVX161", "12/26", "2026-12-18"),
                                           ("BOVAX161W4", "12/26", "2026-12-23"), ("BOVAM1W1", "01/27", None)])
def test_vencimento_provavel(serie, mes, dia):
    v = nc.vencimento_provavel(serie, mes)
    assert (v.isoformat() if v else None) == dia


ACOES = ["1-BOVESPA CVISTA ZZVALE          ON NM D# 100 60,00 6.000,00D",
         "1-BOVESPA VVISTA ZZVALE          ON NM D 100 61,00 6.100,00C",
         "1-BOVESPA CFRACIONARIO ZZVALE          ON NM 10 59,00 590,00D"]


def test_acao_com_day_trade_e_sobra(nota):
    ops, fora, _, avisos = nc.agrupar(nota(ACOES, "12.690,00", "490,30", dc="D"))
    assert fora == [] and avisos == []
    assert [(o["classe"], o["papel"], o["regime"], o["lado"], o["quantidade"], o["preco"]) for o in ops] == [
        ("acao", "ZZVALE ON", "Day trade", "Compra", 100, 60), ("acao", "ZZVALE ON", "Comum", "Compra", 10, 59)]


FIIS = ["1-BOVESPA VVISTA FII ZZ CAPI          ZZTS11          CI @ 50 6,00 300,00C",
        "1-BOVESPA VVISTA FII ZZ CAPI          ZZTS11          CI @# 50 6,20 310,00C"]


def pagina_futuros(linhas=("CWIN Z26 16/12/2026 1 165.700,00 DAY TRADE 10,00D 0,00",
                           "CWIN Z26 16/12/2026 1 165.800,00 DAY TRADE 30,00D 0,00",
                           "VWIN Z26 16/12/2026 2 165.850,00 DAY TRADE 65,50C 0,00"),
                   total="25,50 | C", custos="1,00 | D", liquido="24,50 | C", numero="900"):
    leiaute = f"""        Nr. nota          Folha         Data pregão
              {numero}              1        10/12/2026
     CORRETORA TESTE CTVM S/A
     C.N.P.J: 11.222.333/0001-44           Carta Patente:
C/V  Mercadoria   Vencimento   Quantidade   Preço / Ajuste   Tipo Negócio   Vlr de Operação/Ajuste   D/C   Taxa Operacional

Venda disponível      Compra disponível       Venda Opções        Compra Opções        Valor dos negócios
              0,00            0,00                0,00               0,00                 {total}
IRRF                  IRRF Day Trade (proj.)  Taxa operacional    Taxa registro BM&F   Taxas BM&F (emol+f.gar)
              0,00|           0,24                0,00               0,60                 0,40 | D
            +Outros Custos   Impostos   Ajuste de posição    Ajuste day trade    Total de custos operacionais
                   0,00       0,00        0,00 |                 25,50 | C            {custos}
Outros    IRRF operacional    Total Conta Investimento   Total Conta Normal   Total liquido (#)   Total líquido da nota
      0,00        0,00           0,00|             {liquido}       {liquido}          {liquido}"""
    return "\n".join(linhas), leiaute


def duas_paginas():
    """Nota de duas páginas: os totais da primeira vêm vazios."""
    (c1, _), = paginas(FIIS, "0,00", "0,00", numero="555")
    (c2, l2), = paginas([COMUNS[0]], "661,00", "558,85", numero="555", irrf="0,00")
    return [(c1, l2[:l2.index("Valor das operações")]), (c2, l2)]


@pytest.fixture
def arquivo(monkeypatch):
    """PDF com três notas: futuros (10/12), 555 com FIIs e opção (21/12) e 123 só com opções (21/12)."""
    pags = [*duas_paginas(), pagina_futuros(), *paginas(BOVA, "41,00", "14,85")]
    monkeypatch.setattr(nc, "_paginas", lambda pdf, senha: pags)


def test_varias_notas_no_mesmo_arquivo(arquivo):
    notas = nc.ler_notas(b"")
    assert [(n["numero"], n["futuros"], len(n["negocios"]), n["avisos"]) for n in notas] == [
        ("900", True, 3, []), ("555", False, 3, []), ("123", False, 2, [])]


def test_fii_fica_de_fora_mas_leva_sua_parte_das_taxas(arquivo):
    ops, fora, fiis, avisos = nc.agrupar(nc.ler_notas(b"")[1])
    assert [o["papel"] for o in ops] == ["ZZLEA601"] and fora == [] and avisos == []
    assert [(f["papel"], f["compra"], f["venda"], f["valor"]) for f in fiis] == [("ZZTS11", 0, 100, 610)]
    assert ops[0]["taxas"] + fiis[0]["taxas"] == D("0.15") and ops[0]["taxas"] == D("0.01")


def test_futuros_day_trade(arquivo):
    n = nc.ler_notas(b"")[0]
    assert (n["data_liquidacao"], n["taxas"], n["irrf_day_trade"], n["valor_liquido"]) == (None, D("1.00"), D("0.24"), D("24.50"))
    (o,), fora, _, _ = nc.agrupar(n)
    assert (o["classe"], o["papel"], str(o["vencimento"]), o["quantidade"]) == ("futuro", "WINZ26", "2026-12-16", 2)
    assert (o["preco_compra"], o["preco_venda"], o["resultado"], o["taxas"]) == (165750, 165850, D("25.50"), D("1.00"))


def test_futuros_soma_errada_ou_sem_par_nao_importa(monkeypatch):
    monkeypatch.setattr(nc, "_paginas", lambda pdf, senha: [pagina_futuros(total="26,00 | C")])
    with pytest.raises(nc.NotaError, match="nota 900: .*não bate"):
        nc.ler_notas(b"")
    monkeypatch.setattr(nc, "_paginas", lambda pdf, senha: [pagina_futuros(
        ["CWIN Z26 16/12/2026 1 165.700,00 DAY TRADE 10,00C 0,00"], total="10,00 | C", liquido="9,00 | C")])
    with pytest.raises(nc.NotaError, match="quantidades diferentes"):
        nc.agrupar(nc.ler_notas(b"")[0])


def test_ir_soma_futuros_no_day_trade():
    from datetime import date

    from app.painel import apurar_ir
    op = {"data_desfecho": date(2026, 12, 21), "regime": "Day trade", "resultado_tributavel": D("100")}
    fut = lambda m, v: {"data": date(2026, m, 10), "regime": "Day trade", "resultado": D(v)}
    nov, dez = apurar_ir([op], (), [fut(11, "-30"), fut(12, "-12.50")])
    d = dez["categorias"]["day"]
    assert (d["resultado_opcoes"], d["resultado_futuros"], d["resultado"]) == (100, D("-12.50"), D("87.50"))
    assert (d["prejuizo_compensado"], d["base_calculo"], d["imposto"]) == (30, D("57.50"), D("11.50"))
    assert dez["categorias"]["swing"]["resultado_futuros"] == 0 and dez["resultado_mes"] == D("87.50")


RF = ["1-BOVESPA CVISTA INVESTO LFTS          F11 100 10,00 1.000,00D",
      "1-BOVESPA VVISTA INVESTO LFTB          F11 50 20,00 1.000,00C"]


def test_etf_de_tesouro_selic_e_renda_fixa(nota):
    ops, fora, fiis, avisos = nc.agrupar(nota(RF + [RF[1].replace("LFTB", "LFTS")], "3.000,00", "999,85", irrf="0,00"))
    assert fora == fiis == avisos == []  # compra e venda no mesmo dia não viram day trade
    assert [(o["classe"], o["papel"], o["regime"], o["lado"]) for o in ops] == [
        ("rf", "LFTS11", "Comum", "Compra"), ("rf", "LFTS11", "Comum", "Venda"), ("rf", "LFTB11", "Comum", "Venda")]


def test_irrf_por_operacao_deixa_fii_de_fora(nota):
    # venda comum de ação (900,00) e de FII (100,00) com IRRF de 2,00 descontado do líquido: 1,80 e 0,20
    n = nota(["1-BOVESPA VVISTA ZZVALE          ON NM 10 90,00 900,00C",
              "1-BOVESPA VVISTA FII ZZ CAPI          ZZTS11          CI 10 10,00 100,00C"],
             "1.000,00", "997,85", irrf="0,00", irrf_op="2,00")
    assert n["avisos"] == [] and nc.agrupar(n)[0][0]["irrf"] == D("1.80")


def test_irrf_comum_nao_descontado_nao_conta_e_o_de_day_trade_conta(nota):
    ops = nc.agrupar(nota(BOVA + COMUNS, "123,00", "5,30", dc="D", irrf_op="0,02"))[0]
    assert [o["irrf"] for o in ops] == [D("0.15"), 0, 0]
    ops = nc.agrupar(nota(BOVA + COMUNS, "123,00", "5,32", dc="D", irrf_op="0,02"))[0]
    assert [o["irrf"] for o in ops] == [D("0.15"), 0, D("0.02")]  # comum só na venda


def test_darf_abate_irrf_e_acumula_abaixo_do_minimo():
    from datetime import date

    from app.painel import apurar_darf
    imp = lambda m, v: {"mes": m, "imposto_devido": D(v)}
    ret = lambda a, m, reg, v: {"data": date(a, m, 10), "regime": reg, "valor": D(v)}
    linhas = [imp("2026-10", "0"), imp("2026-11", "12"), imp("2026-12", "30"), imp("2027-01", "50")]
    irrf = [ret(2026, 10, "Day trade", "3"), ret(2026, 11, "Comum", "2"), ret(2026, 12, "Day trade", "40")]
    assert apurar_darf(linhas, irrf, "2026-10")["irrf"]["day"]["a_compensar"] == 3
    nov = apurar_darf(linhas, irrf, "2026-11")
    assert (nov["irrf_abatido"], nov["valor"], nov["acumula"]) == (5, 0, 7)
    dez = apurar_darf(linhas, irrf, "2026-12")
    assert (dez["irrf"]["day"]["abatido"], dez["irrf"]["day"]["a_compensar"], dez["acumula"]) == (30, 10, 7)
    jan = apurar_darf(linhas, irrf, "2027-01")  # a sobra do IRRF não passa para o ano seguinte; os R$ 7,00 passam
    assert (jan["irrf_abatido"], jan["valor"], jan["acumula"]) == (0, 57, 0)


def test_rotas_exigem_token_e_validam_arquivo():
    cli = TestClient(app)
    for u in ("previa", ""):
        assert cli.post(f"/painel/api/lancamentos/notas/{u}".rstrip("/"), json={}).status_code == 401


# ---------- integração (rollback) ----------
@pytest.fixture
def conn():
    with psycopg.connect(settings.database_url) as c:
        for f in ("014_nota_corretagem.sql", "015_nota_acoes.sql", "016_futuro_operacao.sql"):
            c.execute((Path(__file__).parent.parent / "sql" / f).read_text().replace("BEGIN;", "").replace("COMMIT;", ""))
        yield c
        c.rollback()


REQ = {"pdf_base64": base64.b64encode(b"x").decode()}


def lote(conn, serie="ZZLEA601", lado="Venda", qtd=100, dia="2026-12-01", taxas="0.10"):
    return conn.execute("INSERT INTO cotacoes.operacao_opcao (lado,data_abertura,serie,tipo,regime,quantidade,"
                        "premio_unitario,taxas_totais) VALUES (%s,%s,%s,'CALL','Comum',%s,2.11,%s) RETURNING id",
                        (lado, dia, serie, qtd, taxas)).fetchone()[0]


def confirmar(p, **trocas):
    return ImportarIn(**REQ, decisoes=[
        {"linha": o["id"], "acao": (a := trocas.get(o["papel"], o["sugestao"])),
         "partes": o["fechamentos"][0]["partes"] if a == "fechamento" else []}
        for n in p["notas"] for o in n["operacoes"] if not o["importada"]])


def ler(conn):
    """Prévia da única nota do arquivo."""
    n, = previa(conn, NotaIn(**REQ))["notas"]
    return n


def itens(r):
    return [i for n in r["notas"] for i in n["itens"]]


def ver(conn, id_):
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT * FROM cotacoes.vw_operacao_opcao WHERE id = %s", (id_,)).fetchone()


@pytest.mark.integration
def test_previa_sugere_e_importacao_grava(conn, nota):
    nota(BOVA + COMUNS, "123,00", "5,30", dc="D")
    i = lote(conn)
    p = ler(conn)
    assert [o["sugestao"] for o in p["operacoes"]] == ["abertura", "fechamento", "abertura"]
    r = importar(conn, confirmar({"notas": [p]}))
    assert [x["acao"] for x in itens(r)] == ["day_trade", "fechamento", "abertura"]
    dt, fe, ab = (ver(conn, x["operacao_ids"][0]) for x in itens(r))
    assert (dt["regime"], dt["desfecho"], dt["resultado_tributavel"]) == ("Day trade", "Recompra", D("14.95"))
    assert fe["id"] == i and fe["desfecho"] == "Recompra" and fe["preco_encerramento_unitario"] == D("0.51")
    assert ab["desfecho"] is None and ab["lado"] == "Venda" and ab["strike"] == D("59.39")
    assert sum(x["taxas_totais"] for x in (dt, fe, ab)) == D("0.25")  # 0,15 da nota + 0,10 da abertura
    with pytest.raises(HTTPException) as e:
        importar(conn, confirmar({"notas": [p]}))
    assert e.value.status_code == 409 and ler(conn)["importada_em"]


@pytest.mark.integration
def test_fechamento_parcial_e_excedente(conn, nota):
    nota([COMUNS[0].replace("100 0,51 51,00D", "300 0,51 153,00D")], "153,00", "153,15", dc="D")
    a, b = lote(conn, qtd=200, taxas=None), lote(conn, qtd=50, dia="2026-12-02")
    o = ler(conn)["operacoes"][0]
    assert [c["lotes"] for c in o["fechamentos"]] == [[a, b], [a], [b]] and "sem taxas" in o["avisos"][0]
    r = importar(conn, confirmar({"notas": [ler(conn)]}))
    assert [(x["lote_id"], x["acao"], x["quantidade"]) for x in itens(r)] == [
        (a, "fechamento", "200"), (b, "fechamento", "50"), (None, "abertura", "50")]


@pytest.mark.integration
def test_ja_lancada_a_mao_vem_como_ignorar(conn, nota):
    nota(BOVA + COMUNS, "123,00", "5,30", dc="D")
    lote(conn, serie="ZZLEA593", dia="2026-12-21")
    p = ler(conn)
    assert p["operacoes"][2]["sugestao"] == "ignorar"
    with pytest.raises(HTTPException) as e:  # insistir em gravar igual não duplica
        importar(conn, confirmar({"notas": [p]}, ZZLEA593="abertura"))
    assert e.value.status_code == 409


@pytest.mark.integration
def test_lote_de_outra_serie_e_reimportacao_apos_excluir(conn, nota):
    nota([COMUNS[1]], "31,00", "30,85", irrf="0,00")
    outro = lote(conn, lado="Compra", serie="ZZLEA601")
    with pytest.raises(HTTPException) as e:
        importar(conn, ImportarIn(**REQ, decisoes=[{"linha": "123:1", "acao": "fechamento",
                                                    "partes": [{"lote_id": outro, "quantidade": 100}]}]))
    assert e.value.status_code == 422
    p = ler(conn)
    id_ = itens(importar(conn, confirmar({"notas": [p]})))[0]["operacao_ids"][0]
    conn.execute("DELETE FROM cotacoes.operacao_opcao WHERE id = %s", (id_,))
    assert ler(conn)["importada_em"] is None
    assert itens(importar(conn, confirmar({"notas": [p]})))


@pytest.mark.integration
def test_acoes_gravam_compra_venda_e_regime(conn, nota):
    nota(ACOES, "12.690,00", "490,30", dc="D")
    p = ler(conn)
    assert [(o["ativo"], o["sugestao"]) for o in p["operacoes"]] == [(None, "lancar")] * 2
    dec = [{"linha": o["id"], "acao": "lancar"} for o in p["operacoes"]]
    with pytest.raises(HTTPException, match="código"):
        importar(conn, ImportarIn(**REQ, decisoes=dec))
    r = importar(conn, ImportarIn(**REQ, decisoes=[{**d, "ativo": "zzvl3"} for d in dec]))
    ids = [i for x in itens(r) for i in x["acao_ids"]]
    linhas = conn.execute("SELECT tipo, regime, quantidade, preco FROM cotacoes.acao_lancamento WHERE id = ANY(%s) "
                          "ORDER BY id", (ids,)).fetchall()
    assert linhas == [("compra", "Day trade", 100, 60), ("venda", "Day trade", 100, 61), ("compra", "Comum", 10, 59)]
    assert conn.execute("SELECT sum(taxas) FROM cotacoes.acao_lancamento WHERE id = ANY(%s)", (ids,)).fetchone()[0] == D("0.15")
    p = ler(conn)
    assert p["importada_em"] and all(o["importada"] for o in p["operacoes"])
    conn.execute("UPDATE cotacoes.acao_lancamento SET cancelado_em = now(), motivo_cancelamento = 'teste' WHERE id = ANY(%s)",
                 (ids,))
    p = ler(conn)
    assert p["importada_em"] is None and [o["ativo"] for o in p["operacoes"]] == ["ZZVL3"] * 2  # código lembrado


@pytest.mark.integration
def test_venda_sem_posicao_nao_grava(conn, nota):
    nota([ACOES[1].replace(" D ", " ")], "6.100,00", "6.099,85", irrf="0,00")
    with pytest.raises(HTTPException) as e:
        importar(conn, ImportarIn(**REQ, decisoes=[{"linha": "123:1", "acao": "lancar", "ativo": "ZZVL3"}]))
    assert e.value.status_code == 422 and "nada foi gravado" in e.value.detail


@pytest.mark.integration
def test_abertura_grava_objeto_e_vencimento(conn, nota):
    nota([COMUNS[1]], "31,00", "30,85", irrf="0,00")
    o = ler(conn)["operacoes"][0]
    assert (o["ativo_objeto"], str(o["vencimento_sugerido"])) == ("ZZLE3", "2027-01-15")
    r = importar(conn, ImportarIn(**REQ, decisoes=[{"linha": "123:1", "acao": "abertura", "ativo_objeto": "zzle3",
                                                    "vencimento": "2027-01-15"}]))
    assert conn.execute("SELECT o.ativo_objeto, a.vencimento::text, a.strike FROM cotacoes.operacao_opcao o "
                        "JOIN cotacoes.ativo a ON a.codigo = o.serie WHERE o.id = %s",
                        (itens(r)[0]["operacao_ids"][0],)).fetchone() == ("ZZLE3", "2027-01-15", D("59.39"))


@pytest.mark.integration
def test_arquivo_com_varias_notas_grava_futuro_e_deixa_ignorada_para_depois(conn, arquivo):
    p = previa(conn, NotaIn(**REQ))
    assert [[o["sugestao"] for o in n["operacoes"]] for n in p["notas"]] == [["lancar"], ["abertura"], ["abertura"]]
    r = importar(conn, confirmar(p, ZZLEA601="ignorar"))
    assert [n["numero"] for n in r["notas"]] == ["900", "123"]  # nota só com linhas ignoradas não é registrada
    assert conn.execute("SELECT contrato, data::text, quantidade, resultado_bruto, taxas FROM cotacoes.futuro_operacao "
                        "WHERE id = %s", itens(r)[0]["futuro_ids"]).fetchone() == ("WINZ26", "2026-12-10", 2, D("25.50"), 1)
    # lendo de novo, só a linha ignorada continua disponível
    p = previa(conn, NotaIn(**REQ))
    assert [[o["importada"] for o in n["operacoes"]] for n in p["notas"]] == [[True], [False], [True]]
    assert [x["papel"] for x in itens(importar(conn, confirmar(p)))] == ["ZZLEA601"]
    # cancelar o minicontrato libera a linha dele
    conn.execute("UPDATE cotacoes.futuro_operacao SET cancelado_em = now(), motivo_cancelamento = 'teste' WHERE id = %s",
                 itens(r)[0]["futuro_ids"])
    assert previa(conn, NotaIn(**REQ))["notas"][0]["operacoes"][0]["sugestao"] == "lancar"


@pytest.mark.integration
def test_linha_ignorada_entra_depois_na_mesma_nota(conn, nota):
    nota(BOVA + COMUNS, "123,00", "5,30", dc="D")
    importar(conn, confirmar({"notas": [ler(conn)]}, ZZLEA593="ignorar"))
    r = importar(conn, confirmar({"notas": [ler(conn)]}))
    assert [x["papel"] for x in itens(r)] == ["ZZLEA593"]
    n = conn.execute("SELECT count(*), max(cardinality(operacao_ids)), max(jsonb_array_length(itens)) "
                     "FROM cotacoes.nota_corretagem WHERE numero = '123'").fetchone()
    assert n == (1, 3, 3)


@pytest.mark.integration
def test_item_gravado_pela_versao_anterior_continua_reconhecido(conn, nota):
    nota([COMUNS[1]], "31,00", "30,85", irrf="0,00")
    id_ = lote(conn, serie="ZZLEA593", dia="2026-12-21")
    conn.execute("INSERT INTO cotacoes.nota_corretagem (corretora_cnpj, corretora, numero, data_pregao, data_liquidacao, "
                 "valor_liquido, taxas, irrf_day_trade, irrf_operacoes, operacao_ids, itens) VALUES ('11.222.333/0001-44', "
                 "'x', '123', '2026-12-21', '2026-12-22', 1, 0, 0, 0, %s, %s::jsonb)",
                 ([id_], f'[{{"linha": 1, "acao": "abertura", "serie": "ZZLEA593", "operacao_id": {id_}}}]'))
    n = ler(conn)
    assert n["importada_em"] and n["operacoes"][0]["importada"]


@pytest.mark.integration
def test_fechamento_de_serie_aberta_no_mesmo_arquivo_espera_a_gravacao(conn, monkeypatch):
    fecha = COMUNS[1].replace("VOPCAO", "COPCAO").replace("31,00C", "31,00D")
    pags = [*paginas([COMUNS[1]], "31,00", "30,85", irrf="0,00"),
            *paginas([fecha], "31,00", "31,15", dc="D", numero="124", irrf="0,00")]
    monkeypatch.setattr(nc, "_paginas", lambda pdf, senha: pags)
    p = previa(conn, NotaIn(**REQ))
    assert [n["operacoes"][0]["sugestao"] for n in p["notas"]] == ["abertura", "ignorar"]
    importar(conn, confirmar(p))
    p = previa(conn, NotaIn(**REQ))
    assert p["notas"][1]["operacoes"][0]["sugestao"] == "fechamento"
    assert itens(importar(conn, confirmar(p)))[0]["acao"] == "fechamento"


@pytest.mark.integration
def test_renda_fixa_grava_aporte_e_resgate(conn, nota):
    nota(RF, "2.000,00", "0,15", dc="D", irrf="0,00")
    conn.execute("UPDATE cotacoes.rf_titulo SET ativo = false, nome = nome || ' antigo ' || id")
    t = conn.execute("INSERT INTO cotacoes.rf_titulo (nome) VALUES ('Investo LFTB (teste)') RETURNING id").fetchone()[0]
    p = ler(conn)
    a, v = p["operacoes"]
    assert (a["sugestao"], a["titulo_id"], v["sugestao"], v["titulo_id"]) == ("lancar", None, "lancar", t)
    dec = [{"linha": a["id"], "acao": "lancar"}, {"linha": v["id"], "acao": "lancar", "titulo_id": t, "ganho": 50, "ir_iof": 7.5}]
    with pytest.raises(HTTPException, match="IR"):
        importar(conn, ImportarIn(**REQ, decisoes=[dec[0] | {"ganho": 1}, dec[1]]))
    r = importar(conn, ImportarIn(**REQ, decisoes=dec))
    assert [(x["acao"], x["titulo"]) for x in itens(r)] == [("aporte", "LFTS11"), ("resgate", "Investo LFTB (teste)")]
    ids = [i for x in itens(r) for i in x["rf_ids"]]
    assert conn.execute("SELECT tipo, valor_bruto, ir_iof FROM cotacoes.rf_lancamento WHERE id = ANY(%s) ORDER BY id",
                        (ids,)).fetchall() == [("aporte", D("1000.08"), 0), ("ganho", 50, D("7.5")), ("resgate", D("999.93"), 0)]
    assert all(o["importada"] for o in ler(conn)["operacoes"])


@pytest.mark.integration
def test_historico_mostra_o_que_cada_nota_gravou(conn, arquivo):
    lote(conn)
    importar(conn, confirmar(previa(conn, NotaIn(**REQ))))
    hs = {n["numero"]: n for n in historico(conn, 100)["itens"]}
    (f,), (z,), (b,) = (hs[k]["itens"] for k in ("900", "555", "123"))
    assert (f["papel"], f["acao"], f["preco"], f["preco_saida"], f["resultado"]) == ("WINZ26", "day_trade", 165750, 165850, D("24.50"))
    assert (z["papel"], z["acao"], z["preco"], z["lote_id"] is not None) == ("ZZLEA601", "fechamento", D("0.51"), True)
    assert (b["preco"], b["preco_saida"], b["resultado"]) == (D("0.13"), D("0.28"), D("14.85"))
    conn.execute("UPDATE cotacoes.futuro_operacao SET cancelado_em = now(), motivo_cancelamento = 'teste' WHERE contrato = 'WINZ26'")
    assert next(n for n in historico(conn, 100)["itens"] if n["numero"] == "900")["itens"][0]["situacao"] == "cancelado"


@pytest.mark.integration
def test_historico_de_acoes_renda_fixa_e_item_antigo(conn, nota):
    nota(ACOES, "12.690,00", "490,30", dc="D")
    p = ler(conn)
    importar(conn, ImportarIn(**REQ, decisoes=[{"linha": o["id"], "acao": "lancar", "ativo": "ZZVL3"} for o in p["operacoes"]]))
    dt, co = next(n for n in historico(conn, 100)["itens"] if n["numero"] == "123")["itens"]
    assert (dt["papel"], dt["preco"], dt["preco_saida"], co["acao"], co["preco"]) == ("ZZVL3", 60, 61, "compra", 59)
    assert D("99.8") < dt["resultado"] < 100 and co["resultado"] is None
    conn.execute("UPDATE cotacoes.nota_corretagem SET itens = '[{\"linha\": 1, \"acao\": \"abertura\", \"serie\": \"ZZX\", "
                 "\"quantidade\": \"100\", \"operacao_id\": -1}]' WHERE numero = '123'")
    i, = next(n for n in historico(conn, 100)["itens"] if n["numero"] == "123")["itens"]
    assert (i["papel"], i["situacao"]) == ("ZZX", "excluído")


@pytest.mark.integration
def test_historico_filtra_por_mes(conn, arquivo):
    importar(conn, confirmar(previa(conn, NotaIn(**REQ))))
    conn.execute("UPDATE cotacoes.nota_corretagem SET data_pregao = '1999-11-10' WHERE numero = '900'")
    h = historico(conn, 100, "1999-11")
    assert [n["numero"] for n in h["itens"]] == ["900"] and {"mes": "1999-11", "notas": 1} in h["meses"]
    assert "900" not in [n["numero"] for n in historico(conn, 100, "2026-12")["itens"]]


@pytest.mark.integration
def test_irrf_das_notas_so_de_lancamentos_ativos(conn, nota):
    nota(BOVA + COMUNS, "123,00", "5,32", dc="D", irrf_op="0,02")
    r = importar(conn, confirmar({"notas": [ler(conn)]}))
    assert [(i["papel"], i["regime"], i["valor"]) for i in irrf_retido(conn) if i["numero"] == "123"] == [
        ("ZZOVX161W4", "Day trade", D("0.15")), ("ZZLEA593", "Comum", D("0.02"))]
    conn.execute("DELETE FROM cotacoes.operacao_opcao WHERE id = %s", itens(r)[0]["operacao_ids"])
    assert [i["papel"] for i in irrf_retido(conn) if i["numero"] == "123"] == ["ZZLEA593"]
    # nota gravada antes de o item ter "papel": a série vale como nome
    conn.execute("UPDATE cotacoes.nota_corretagem SET itens = replace(itens::text, '\"papel\"', '\"serie\"')::jsonb "
                 "WHERE numero = '123'")
    assert [i["papel"] for i in irrf_retido(conn) if i["numero"] == "123"] == ["ZZLEA593"]
