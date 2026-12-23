import io
import zipfile
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app import b3_cotahist as b3


def linha(codigo, mercado, strike="0000000003448", venc="20270115"):
    l = "01" + "20261221" + "78" + codigo.ljust(12) + mercado
    return l.ljust(188) + strike + "0" + venc + "0000001".ljust(35)


def arquivo(*linhas):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("COTAHIST.TXT", "\n".join(["00COTAHIST", *linhas, "99COTAHIST"]).encode("latin-1"))
    return b.getvalue()


def cliente(por_dia, pedidos=None):
    def resp(req):
        dia = req.url.path[-12:-4]
        if pedidos is not None:
            pedidos.append(dia)
        return httpx.Response(200, content=por_dia[dia]) if dia in por_dia else httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(resp))


def test_ler_series_so_opcoes():
    s = b3.ler_series("\n".join([linha("PETRA380", "070"), linha("PETRM340W1", "080"), linha("PETR4", "010")]))
    assert s == {"PETRA380": (date(2027, 1, 15), Decimal("34.48")), "PETRM340W1": (date(2027, 1, 15), Decimal("34.48"))}


def test_procurar_volta_pregoes_e_para_quando_acha_tudo():
    pedidos = []
    dias = {"21122026": arquivo(linha("PETRA380", "070")), "18122026": arquivo(linha("VALEA700", "070")),
            "17122026": arquivo()}
    with cliente(dias, pedidos) as c:
        r = b3.procurar(c, {"PETRA380", "VALEA700"}, date(2026, 12, 22))
    assert set(r) == {"PETRA380", "VALEA700"} and pedidos == ["22122026", "21122026", "18122026"]


def test_procurar_limita_pregoes():
    pedidos = []
    dias = {f"{d:02d}122026": arquivo() for d in range(1, 23)}
    with cliente(dias, pedidos) as c:
        assert b3.procurar(c, {"XXXXA1"}, date(2026, 12, 22)) == {} and len(pedidos) == b3.MAX_PREGOES


def test_arquivo_invalido():
    with cliente({"21122026": b"<html>"}) as c, pytest.raises(b3.B3Error):
        b3.baixar(c, date(2026, 12, 21))
