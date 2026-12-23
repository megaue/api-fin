from datetime import datetime, date
from io import BytesIO
from unittest.mock import MagicMock
from zipfile import ZipFile

import httpx
import pytest

from app import rotina_mt as mt, margem_dados, posicoes
from app.margem import MargemError

DIA = date(2026, 12, 22)


@pytest.mark.parametrize("hora,ativa", [("03:59", False), ("04:00", True), ("06:45", True),
                                        ("07:00", True), ("07:01", False)])
def test_janela(hora, ativa):
    assert mt.janela(datetime.fromisoformat(f"{DIA}T{hora}")) is ativa


def baixar(monkeypatch, corpo):
    def stream(method, url, **kwargs):
        assert url.endswith("filelist=MT261222.zip,")
        return httpx.Client(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=corpo))).stream(method, url)
    monkeypatch.setattr(mt.httpx, "stream", stream)
    return mt.baixar(DIA)


def test_html(monkeypatch):
    with pytest.raises(MargemError):
        baixar(monkeypatch, b"<html>indisponivel</html>")


@pytest.mark.parametrize("nova", [True, False])
def test_importacao(monkeypatch, nova):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("MaximumTheoreticalMargin.csv", "2026-12-22;maximumTheoreticalMargin;1\n"
                   "INSTRUMENT;ID1;ORIG;BVMF;10.5;PETR4\nMTM;2;-1;-2;3;3;\n")
    arq = baixar(monkeypatch, buf.getvalue())
    monkeypatch.setattr(mt, "baixar", lambda dia: arq)
    monkeypatch.setattr(margem_dados, "importar", MagicMock(return_value=(1, nova)))
    gravar = MagicMock()
    monkeypatch.setattr(margem_dados, "gravar_instrumentos", gravar)
    remover = MagicMock()
    monkeypatch.setattr(margem_dados, "remover_outras_mt", remover)
    mt.executar(MagicMock(), DIA, datetime.now())
    assert gravar.call_count == int(nova)
    remover.assert_not_called()


def test_topo_sem_base():
    req = MagicMock()
    cur = req.app.state.pool.connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = None
    assert posicoes.mt_atual(req) == {"data_base": None, "criado_em": None}
