import copy
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.analises import AnaliseRequest, hash_conteudo, hash_dados
from app.config import settings
from app.main import app

from .conftest import INTEGRACAO

URL = "/v1/monitoramento-opcoes/analises"
BODY = {
    "periodo": {"inicio": "2026-12-02T16:10:00-03:00", "fim": "2026-12-02T17:10:00-03:00"},
    "moeda": "BRL",
    "operacoes": [{
        "id_operacao": "PETRX429-venda-2026-11-30",
        "status": "estimativa",
        "fluxo_montagem": 180.00,
        "fluxo_saida_estimado": -160.00,
        "resultado_bruto_estimado": 20.00,
        "pontas": [{
            "codigo": "PETRX429", "lado_saida": "compra", "quantidade": 200,
            "preco_saida_unitario": 0.80, "fonte_preco_saida": "ultimo_negocio",
            "preco_saida_em": "2026-12-02T17:05:50-03:00",
        }],
    }],
}


def body(**mut):
    b = copy.deepcopy(BODY)
    b.update(mut)
    return b


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
    if not INTEGRACAO:
        return
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("DELETE FROM cotacoes.analise WHERE idempotency_key LIKE 'teste-%'")


@pytest.fixture
def h():
    return {"Authorization": f"Bearer {settings.api_token}",
            "Idempotency-Key": f"teste-{uuid.uuid4()}"}


# ---- validação (não precisa de gravação) ----
def test_hash_ignora_formato_numerico_e_fuso():
    a = AnaliseRequest(**BODY)
    b = copy.deepcopy(BODY)
    b["operacoes"][0]["fluxo_montagem"] = 180.0
    b["periodo"]["inicio"] = "2026-12-02T19:10:00+00:00"
    assert hash_conteudo(a) == hash_conteudo(AnaliseRequest(**b))


def test_sem_token_401(client, h):
    assert client.post(URL, json=BODY, headers={"Idempotency-Key": h["Idempotency-Key"]}).status_code == 401
    assert client.post(URL, json=BODY, headers={**h, "Authorization": "Bearer errado"}).status_code == 401


def test_sem_idempotency_key_422(client, h):
    assert client.post(URL, json=BODY, headers={"Authorization": h["Authorization"]}).status_code == 422


def test_resultado_inconsistente_422(client, h):
    b = copy.deepcopy(BODY)
    b["operacoes"][0]["resultado_bruto_estimado"] = 25
    assert client.post(URL, json=b, headers=h).status_code == 422


def test_dados_insuficientes_com_valor_422(client, h):
    b = copy.deepcopy(BODY)
    b["operacoes"][0]["status"] = "dados_insuficientes"
    assert client.post(URL, json=b, headers=h).status_code == 422


def test_estimativa_ponta_sem_preco_422(client, h):
    b = copy.deepcopy(BODY)
    b["operacoes"][0]["pontas"][0]["preco_saida_unitario"] = None
    assert client.post(URL, json=b, headers=h).status_code == 422


# ---- idempotência (grava no banco de homologação) ----
@pytest.mark.integration
def test_cria_reenvia_e_conflita(client, h):
    r1 = client.post(URL, json=BODY, headers=h)
    assert r1.status_code == 201, r1.text
    r2 = client.post(URL, json=BODY, headers=h)
    assert r2.status_code == 200
    assert r2.json()["id_analise"] == r1.json()["id_analise"]

    outro = copy.deepcopy(BODY)
    outro["operacoes"][0]["fluxo_montagem"] = 181
    outro["operacoes"][0]["resultado_bruto_estimado"] = 21
    assert client.post(URL, json=outro, headers=h).status_code == 409

    with psycopg.connect(settings.database_url) as conn:
        n = conn.execute(
            "SELECT count(*) FROM cotacoes.analise WHERE idempotency_key = %s", (h["Idempotency-Key"],)
        ).fetchone()[0]
    assert n == 1


@pytest.mark.integration
def test_dados_insuficientes_grava_nulos(client, h):
    b = copy.deepcopy(BODY)
    op = b["operacoes"][0]
    op.update(status="dados_insuficientes", fluxo_saida_estimado=None, resultado_bruto_estimado=None)
    op["pontas"][0].update(preco_saida_unitario=None, fonte_preco_saida=None, preco_saida_em=None)
    r = client.post(URL, json=b, headers=h)
    assert r.status_code == 201, r.text
    with psycopg.connect(settings.database_url) as conn:
        row = conn.execute(
            "SELECT status, fluxo_saida_estimado, resultado_bruto_estimado "
            "FROM cotacoes.analise_operacao WHERE id_analise = %s", (r.json()["id_analise"],)
        ).fetchone()
    assert row == ("dados_insuficientes", None, None)


def test_email_montado_e_envio_nao_quebra(monkeypatch):
    from datetime import datetime, timezone
    from app import notificacao
    from app.analises import AnaliseRequest

    corpo = {
        "periodo": {"inicio": "2026-12-02T10:00:00-03:00", "fim": "2026-12-02T17:10:00-03:00"},
        "moeda": "BRL",
        "operacoes": [{
            "id_operacao": "op-1", "status": "dados_insuficientes", "fluxo_montagem": "100.00",
            "pontas": [{"codigo": "PETRA100", "lado_saida": "venda", "quantidade": 1}],
        }],
    }
    req = AnaliseRequest(**corpo)
    pl = notificacao.montar_payload("id-1", datetime.now(timezone.utc), "k", req)
    assert pl["to"] == "lucviery@gmail.com" and "op-1" in pl["body"]

    chamadas = []

    class Resp:
        status_code = 201
        text = ""
    monkeypatch.setattr(notificacao.settings, "locaweb_api_token", "tok")
    monkeypatch.setattr(notificacao.httpx, "post", lambda url, **k: chamadas.append((url, k)) or Resp())
    notificacao.notificar_analise("id-1", None, "k", req)
    assert chamadas[0][0].endswith("/v1/messages")
    assert chamadas[0][1]["headers"] == {"x-auth-token": "tok"}

    def quebra(*a, **k):
        raise OSError("sem rede")
    monkeypatch.setattr(notificacao.httpx, "post", quebra)
    notificacao.notificar_analise("id-1", None, "k", req)  # não levanta


def test_comentario_no_email_abaixo_da_tabela():
    from datetime import datetime, timezone
    from app import notificacao
    from app.analises import AnaliseRequest, hash_conteudo, hash_dados

    base = {
        "periodo": {"inicio": "2026-12-02T10:00:00-03:00", "fim": "2026-12-02T17:10:00-03:00"},
        "moeda": "BRL",
        "operacoes": [{
            "id_operacao": "op-1", "status": "dados_insuficientes", "fluxo_montagem": "100.00",
            "pontas": [{"codigo": "PETRA100", "lado_saida": "venda", "quantidade": 1}],
        }],
    }
    com = AnaliseRequest(**base, comentario_analise="Resumo:\nMercado <volátil>.\n\n- item um\n- item dois")
    html = notificacao.montar_html("id", datetime.now(timezone.utc), "k", com)
    assert html.index("</table>") < html.index("Comentário da análise")
    assert "&lt;volátil&gt;" in html and "<li" in html and "<strong>Resumo:</strong>" in html
    sem = AnaliseRequest(**base, comentario_analise="   ")
    assert sem.comentario_analise is None
    assert "Comentário da análise" not in notificacao.montar_html("id", datetime.now(timezone.utc), "k", sem)
    assert hash_conteudo(com) != hash_conteudo(sem)


# ---- duplicidade por conteúdo (hash_dados) ----
def test_hash_dados_ignora_periodo_comentario_fonte():
    a = AnaliseRequest(**BODY)
    b = copy.deepcopy(BODY)
    b["periodo"]["fim"] = "2026-12-02T18:10:00-03:00"
    b["comentario_analise"] = "outro texto"
    b["operacoes"][0]["pontas"][0]["fonte_preco_saida"] = "outra_fonte"
    assert hash_dados(AnaliseRequest(**b)) == hash_dados(a)
    assert hash_conteudo(AnaliseRequest(**b)) != hash_conteudo(a)


def test_hash_dados_muda_com_preco_ou_horario():
    a = hash_dados(AnaliseRequest(**BODY))
    p = copy.deepcopy(BODY)
    p["operacoes"][0]["pontas"][0]["preco_saida_unitario"] = 0.81
    p["operacoes"][0]["fluxo_saida_estimado"] = -162.00
    p["operacoes"][0]["resultado_bruto_estimado"] = 18.00
    assert hash_dados(AnaliseRequest(**p)) != a
    t = copy.deepcopy(BODY)
    t["operacoes"][0]["pontas"][0]["preco_saida_em"] = "2026-12-02T17:06:00-03:00"
    assert hash_dados(AnaliseRequest(**t)) != a


@pytest.mark.integration
def test_duplicada_da_ultima_nao_grava(client, h):
    r1 = client.post(URL, json=BODY, headers=h)
    assert r1.status_code == 201 and r1.json()["duplicada"] is False
    h2 = {**h, "Idempotency-Key": f"teste-{uuid.uuid4()}"}
    r2 = client.post(URL, json=body(comentario_analise="texto diferente"), headers=h2)
    assert r2.status_code == 200
    assert r2.json()["duplicada"] is True
    assert r2.json()["id_analise"] == r1.json()["id_analise"]
    with psycopg.connect(settings.database_url) as conn:
        n = conn.execute("SELECT count(*) FROM cotacoes.analise WHERE idempotency_key = %s",
                         (h2["Idempotency-Key"],)).fetchone()[0]
    assert n == 0
