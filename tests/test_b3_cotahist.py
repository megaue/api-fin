import io
import zipfile
from datetime import date
from decimal import Decimal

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
