import io
import zipfile
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app import b3_cotahist as b3

DEZ21 = date(2026, 12, 21)


def linha(codigo, mercado="080", strike="0000000016100", venc="20261223", pregao="20261221"):
    l = "01" + pregao + "78" + codigo.ljust(12) + mercado
    return l.ljust(188) + strike + "0" + venc + "0000001".ljust(35)


def texto(*linhas):
    return "\r\n".join(["00COTAHIST.2026BOVESPA", *linhas, "99COTAHIST"]).encode("latin-1")


def compactar(conteudo, nome="COTAHIST_D21122026.TXT"):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(nome, conteudo)
    return b.getvalue()


def test_le_zip_e_txt_so_das_series_pedidas():
    t = texto(linha("BOVAX161W4"), linha("PETRA380"), linha("BOVA11", "010"))
    esperado = (DEZ21, {"BOVAX161W4": (date(2026, 12, 23), Decimal(161))})
    refs = {"BOVAX161W4": DEZ21, "BOVA11": DEZ21}
    assert b3.ler_arquivo(t, refs) == esperado and b3.ler_arquivo(compactar(t), refs) == esperado


def test_arquivo_anual_usa_o_pregao_mais_proximo_da_operacao():
    t = texto(linha("PETRA380", strike="0000000003448", venc="20270115", pregao="20261221"),
              linha("PETRA380", strike="0000000003344", venc="20270115", pregao="20261222"))
    assert b3.ler_arquivo(t, {"PETRA380": DEZ21})[1]["PETRA380"][1] == Decimal("34.48")
    assert b3.ler_arquivo(t, {"PETRA380": date(2026, 12, 22)})[1]["PETRA380"][1] == Decimal("33.44")


def test_nao_usa_contrato_de_outro_ano():
    t = texto(linha("BBDCX160", venc="20271217", pregao="20271126"))
    assert b3.ler_arquivo(t, {"BBDCX160": date(2026, 11, 27)})[1] == {}
    t = texto(linha("BBDCX160", venc="20261118", pregao="20261116"))
    assert b3.ler_arquivo(t, {"BBDCX160": date(2026, 11, 27)})[1] == {}


@pytest.mark.parametrize("bruto", [b"<html>", b"PK\x03\x04quebrado", compactar(b"x", "outro.csv"), texto(),
                                   texto(linha("BOVAX161W4", venc="xxxxxxxx"))])
def test_arquivo_invalido(bruto):
    with pytest.raises(b3.B3Error):
        b3.ler_arquivo(bruto, {"BOVAX161W4": DEZ21})


def test_pregao_sugerido(monkeypatch):
    base = {"strike": None, "vencimento": None}
    monkeypatch.setattr(b3, "ler_ativos", lambda c: [
        base | {"codigo": "BOVAX161W4", "so_encerrada": True, "em_carteira": False, "negociada_em": DEZ21},
        base | {"codigo": "PETRA380", "so_encerrada": False, "em_carteira": True, "negociada_em": date(2026, 12, 1)}])
    assert [(p["codigo"], p["pregao"]) for p in b3.pendentes(None, date(2026, 12, 28))] == [
        ("BOVAX161W4", DEZ21), ("PETRA380", date(2026, 12, 25))]


def cliente(por_dia, pedidos):
    def resp(req):
        dia = req.url.path[-12:-4]
        pedidos.append(dia)
        return httpx.Response(200, content=por_dia[dia]) if dia in por_dia else httpx.Response(404)
    return httpx.MockTransport(resp)


def test_procurar_volta_pregoes_e_para_quando_acha_tudo():
    pedidos = []
    dias = {"21122026": compactar(texto(linha("BOVAX161W4"))), "18122026": compactar(texto(linha("VALEA700", pregao="20261218"))),
            "17122026": compactar(texto(linha("X")))}
    with httpx.Client(transport=cliente(dias, pedidos)) as c:
        r = b3.procurar(lambda d: b3.baixar(c, d), {"BOVAX161W4": DEZ21, "VALEA700": DEZ21}, date(2026, 12, 22))
    assert set(r) == {"BOVAX161W4", "VALEA700"} and pedidos == ["22122026", "21122026", "18122026"]


def test_procurar_limita_pregoes():
    pedidos = []
    dias = {f"{d:02d}122026": compactar(texto(linha("X"))) for d in range(1, 23)}
    with httpx.Client(transport=cliente(dias, pedidos)) as c:
        assert b3.procurar(lambda d: b3.baixar(c, d), {"XXXXA1": DEZ21}, date(2026, 12, 22)) == {} and len(pedidos) == b3.MAX_PREGOES


def test_rotina_usa_o_pregao_da_operacao_encerrada(monkeypatch):
    def serie(codigo, negociada, encerrada=True):
        return {"codigo": codigo, "strike": None, "vencimento": None, "so_encerrada": encerrada,
                "em_carteira": not encerrada, "negociada_em": negociada}
    nov27 = date(2026, 11, 27)
    monkeypatch.setattr(b3, "ler_ativos", lambda c: [serie("BBDCX160", nov27), serie("LWSAX326", nov27),
                                                     serie("BOVAX161W4", DEZ21), serie("PETRA380", nov27, False),
                                                     serie("ITSAB150", date(2025, 12, 3), False)])
    monkeypatch.setattr(b3, "completar_cadastro", lambda cur, series: sorted(series))
    dias = {"27112026": compactar(texto(linha("BBDCX160", venc="20261218", pregao="20261127"),
                                        linha("LWSAX326", venc="20261218", pregao="20261127"))),
            "21122026": compactar(texto(linha("BOVAX161W4"), linha("PETRA380", venc="20270115"))),
            "03122025": compactar(texto(linha("ITSAB150", venc="20270219", pregao="20251203")))}

    class Conexao:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return self
    pedidos = []
    feitos = b3.completar_pela_b3(Conexao, date(2026, 12, 22), cliente(dias, pedidos))
    assert feitos == ["BBDCX160", "BOVAX161W4", "ITSAB150", "LWSAX326", "PETRA380"]
    assert len(pedidos) == len(set(pedidos)) and pedidos[-2:] == ["27112026", "03122025"]  # um pedido por arquivo


def test_sem_pendencia_nao_acessa_a_b3(monkeypatch):
    monkeypatch.setattr(b3, "ler_ativos", lambda c: [])
    pedidos = []
    assert b3.completar_pela_b3(None, DEZ21, cliente({}, pedidos)) == [] and pedidos == []


def test_b3_fora_do_ar():
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c, pytest.raises(b3.B3Error):
        b3.procurar(lambda d: b3.baixar(c, d), {"PETRA380": DEZ21}, DEZ21)
