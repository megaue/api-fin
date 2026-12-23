from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest

from app import mais_retorno as mr

AGORA = datetime(2026, 12, 22, 20, 0, tzinfo=mr.TZ)  # terça-feira


def ativo(codigo, ultimo=None, strike=None, venc=None, carteira=False, situacao=None, consultado=None,
          coleta=False, encerrada=False):
    return {"codigo": codigo, "em_carteira": carteira, "strike": strike, "vencimento": venc, "situacao": situacao,
            "consultado_em": consultado, "ultimo_pregao": ultimo, "na_coleta": coleta, "so_encerrada": encerrada}


def cliente(resposta):
    return httpx.Client(base_url="https://x/api", transport=httpx.MockTransport(resposta))


def test_fila_comeca_por_sem_preco_e_incompletos():
    velho, mais_velho, jan, dez = date(2026, 12, 17), date(2026, 12, 10), date(2027, 1, 15), Decimal(10)
    fila = mr.montar_fila([
        ativo("VALEA598", velho, strike=dez, venc=jan, carteira=True),
        ativo("ITUBA400", mais_velho, strike=dez, venc=jan),
        ativo("PETRA380", velho, venc=jan),
        ativo("BBASA200", strike=dez, venc=jan),
        ativo("CMIGA120", carteira=True),
    ], AGORA)
    assert [a["codigo"] for a in fila] == ["CMIGA120", "BBASA200", "PETRA380", "VALEA598", "ITUBA400"]


def test_fila_so_tem_opcoes_sem_preco_na_coleta():
    fila = mr.montar_fila([ativo("PETR4", carteira=True), ativo("LFTS11"), ativo("PETRA380", carteira=True, coleta=True),
                           ativo("VALEA598")], AGORA)
    assert [a["codigo"] for a in fila] == ["VALEA598"]


def test_fila_ignora_vencida_em_dia_e_ja_consultada():
    ontem = datetime(2026, 12, 21, 12, tzinfo=mr.TZ)
    fila = mr.montar_fila([
        ativo("PETRL380", venc=date(2026, 12, 18)),
        ativo("PETRA380", date(2026, 12, 21)),
        ativo("AAAAA1", situacao="sem_negocio", consultado=AGORA),
        ativo("BBBBA1", situacao="nao_encontrado", consultado=ontem),
        ativo("CCCCA1", situacao="sem_negocio", consultado=ontem, carteira=True),
        ativo("DDDDA1", situacao="sem_negocio", consultado=ontem),
    ], AGORA)
    assert [a["codigo"] for a in fila] == ["CCCCA1"]


def test_operacao_encerrada_completa_cadastro_sem_buscar_preco(monkeypatch):
    # day trade: aberta e encerrada no mesmo dia, sem cadastro em cotacoes.ativo
    ativos = [ativo("BOVAX161W4", encerrada=True)]
    assert mr.montar_fila(ativos, AGORA) == []
    assert mr._incompletos(ativos, AGORA.date()) == [{"codigo": "BOVAX161W4", "falta": ["strike", "vencimento"]}]

    serie, gravadas, leituras = (date(2026, 12, 23), Decimal(161)), [], []
    def ler(conectar):
        leituras.append(1)
        return ativos if len(leituras) == 1 else [ativo("BOVAX161W4", strike=serie[1], venc=date(2099, 12, 23), encerrada=True)]
    def sem_rede(req):
        raise AssertionError(f"não deveria consultar {req.url}")
    monkeypatch.setattr(mr.settings, "mais_retorno_token", "teste")
    monkeypatch.setattr(mr, "_ler_ativos", ler)
    monkeypatch.setattr(mr, "procurar", lambda c, codigos, hoje: {k: serie for k in codigos})
    monkeypatch.setattr(mr, "completar_cadastro", lambda cur, series: gravadas.append(series) or sorted(series))

    class Conexao:
        def cursor(self, **k):
            return nullcontext()
    r = mr.atualizar(lambda: nullcontext(Conexao()), transporte=httpx.MockTransport(sem_rede))
    assert gravadas == [{"BOVAX161W4": serie}] and r["cadastro_completado"] == ["BOVAX161W4"]
    assert r["erros"] == [] and r["atualizados"] == [] and r["cadastro_incompleto"] == []


def test_pregao_esperado_pula_fim_de_semana():
    assert mr.pregao_esperado(date(2026, 12, 21)) == date(2026, 12, 18)
    assert mr.pregao_esperado(date(2026, 12, 22)) == date(2026, 12, 21)


def test_campos_faltantes_so_para_opcao():
    assert mr.campos_faltantes(ativo("PETRA380")) == ["strike", "vencimento"]
    assert mr.campos_faltantes(ativo("PETR4")) == [] and mr.campos_faltantes(ativo("LFTS11")) == []


def test_busca_preserva_decimal_e_pede_sem_ajuste():
    def resp(req):
        assert req.url.path == "/api/quotes/petra380:b3"
        assert dict(req.url.params) == {"start_date": "2026-12-12", "adjusted": "false"}
        return httpx.Response(200, text='{"quotes":[{"d":"2026-12-18","c":6.38},{"d":"2026-12-21","c":6.99}]}')
    with cliente(resp) as c:
        assert mr.buscar_fechamentos(c, "PETRA380", date(2026, 12, 12)) == [
            (date(2026, 12, 18), Decimal("6.38")), (date(2026, 12, 21), Decimal("6.99"))]


def test_busca_404_e_erros():
    with cliente(lambda r: httpx.Response(404)) as c:
        assert mr.buscar_fechamentos(c, "XXXX3", date(2026, 12, 12)) is None
    for codigo in (401, 429, 500):
        with cliente(lambda r: httpx.Response(codigo)) as c, pytest.raises(mr.MaisRetornoError):
            mr.buscar_fechamentos(c, "XXXX3", date(2026, 12, 12))
    with cliente(lambda r: httpx.Response(200, text="<html>")) as c, pytest.raises(mr.MaisRetornoError):
        mr.buscar_fechamentos(c, "XXXX3", date(2026, 12, 12))


def test_sem_token_nao_consulta(monkeypatch):
    monkeypatch.setattr(mr.settings, "mais_retorno_token", "")
    with pytest.raises(mr.MaisRetornoError):
        mr.atualizar(lambda: nullcontext())
