"""Coleta diária do arquivo de margem da B3, no processo da API."""
import logging
import re
import threading
from html.parser import HTMLParser
from datetime import datetime

import httpx
from psycopg.types.json import Jsonb

from .mais_retorno import TZ
from .margem_import import ler_mt_zip, MAX_ZIP_INTERNO

log = logging.getLogger("rotina_mt")
URL = "https://www.b3.com.br/pesquisapregao/download?filelist="
ROTINA = "b3_mt"


PAGINA = ("https://www.b3.com.br/pt_br/market-data-e-indices/servicos-de-dados/"
          "market-data/historico/boletins-diarios/pesquisa-por-pregao/")


class _CamposMT(HTMLParser):
    def __init__(self):
        super().__init__()
        self.campos = {}

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            campo = dict(attrs)
            if campo.get("id"):
                self.campos[campo["id"]] = campo.get("value")


def data_publicada(html, hoje):
    # Cada arquivo tem seu próprio calendário. A B3 preenche o campo via jQuery.
    pagina = _CamposMT()
    pagina.feed(html)
    ids = [k for k, v in pagina.campos.items() if v == "MT{YYMMDD}.zip"]
    if len(ids) != 1:
        raise ValueError("Campo MT ausente ou ambíguo na B3")
    campo = ids[0] + ".date"
    valores = re.findall(
        rf"""input\[name=['"]{re.escape(campo)}['"]\]['"]\)\s*\.val\(\s*['"]([^'"]+)['"]""",
        html)
    if pagina.campos.get(campo):
        valores.append(pagina.campos[campo])
    if len(set(valores)) != 1:
        raise ValueError("Data MT ausente ou ambígua na B3")
    data = datetime.strptime(valores[0], "%d/%m/%Y").date()
    if data > hoje:
        raise ValueError("Data MT futura na B3")
    return data


def consultar_data(hoje):
    resposta = httpx.get(PAGINA, follow_redirects=True, timeout=httpx.Timeout(120, connect=15))
    resposta.raise_for_status()
    return data_publicada(resposta.text, hoje)


def baixar(dia):
    nome = dia.strftime("MT%y%m%d.zip")
    dados = bytearray()
    with httpx.stream("GET", URL + nome + ",", follow_redirects=True,
                      timeout=httpx.Timeout(120, connect=15)) as resposta:
        resposta.raise_for_status()
        for parte in resposta.iter_bytes(65536):
            if len(dados) + len(parte) > MAX_ZIP_INTERNO:
                raise ValueError("MT excede o limite de download")
            dados.extend(parte)
    bruto = bytes(dados)
    arq = ler_mt_zip(bruto)
    if not arq["instrumentos"] or arq["data_base"] > dia:
        raise ValueError("MT vazio ou com data-base futura")
    return arq


def janela(agora):
    minuto = agora.hour * 60 + agora.minute
    return 240 <= minuto <= 480


def reservar(conectar, dia):
    # Reserva curta, sem prender uma conexão enquanto a B3 responde.
    with conectar() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO cotacoes.rotina_execucao AS r (rotina, dia)
            VALUES (%s, %s)
            ON CONFLICT (rotina, dia) DO UPDATE SET
                iniciado_em = now(), terminado_em = NULL, resultado = NULL
            WHERE date_bin(interval '15 minutes', r.iniciado_em, timestamptz '2000-01-01 UTC')
                  < date_bin(interval '15 minutes', now(), timestamptz '2000-01-01 UTC')
              AND (r.terminado_em IS NOT NULL OR r.iniciado_em <= now() - interval '15 minutes')
              AND ((r.resultado->>'ok') IS DISTINCT FROM 'true'
                   OR r.resultado->>'sem_novidade' = 'true')
            RETURNING iniciado_em
        """, (ROTINA, dia))
        linha = cur.fetchone()
        return linha[0] if linha else None


def executar(conectar, dia, inicio):
    from psycopg.rows import dict_row
    from . import margem_dados as dados

    try:
        publicada = consultar_data(dia)
        with conectar() as conn, conn.cursor(row_factory=dict_row) as cur:
            ultima = max(dados.datas_mt(cur), default=None)
            if ultima and ultima >= publicada:
                finalizar(cur, dia, inicio, {"ok": True, "data_base": ultima.isoformat(),
                                             "publicada": publicada.isoformat(), "nova": False,
                                             "sem_novidade": True})
                log.info("MT já atualizado: base=%s publicada=%s", ultima, publicada)
                return
        arq = baixar(publicada)
        with conectar() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT dia FROM cotacoes.rotina_execucao WHERE rotina=%s AND dia=%s "
                        "AND iniciado_em=%s FOR UPDATE", (ROTINA, dia, inicio))
            if not cur.fetchone():
                return
            ident, nova = dados.importar(
                cur, "MT", arq["data_base"], arq["versao_leiaute"], arq["sha256_conteudo"],
                arq["sha256_arquivo"], arq["n_instrumentos"], arq["n_registros"])
            if nova:
                dados.gravar_instrumentos(cur, ident, arq["instrumentos"])
            finalizar(cur, dia, inicio, {"ok": True, "data_base": arq["data_base"].isoformat(),
                                         "id": ident, "nova": nova})
        log.info("MT dia=%s base=%s id=%s nova=%s", dia, arq["data_base"], ident, nova)
    except Exception as exc:
        log.exception("Falha na coleta MT de %s", dia)
        with conectar() as conn, conn.cursor() as cur:
            finalizar(cur, dia, inicio, {"ok": False, "erro": type(exc).__name__})


def finalizar(cur, dia, inicio, resultado):
    cur.execute("UPDATE cotacoes.rotina_execucao SET terminado_em=now(), resultado=%s "
                "WHERE rotina=%s AND dia=%s AND iniciado_em=%s",
                (Jsonb(resultado), ROTINA, dia, inicio))


def _laco(conectar, parar):
    anterior = None
    while not parar.is_set():
        agora = datetime.now(TZ)
        faixa = (agora.date(), agora.hour, agora.minute // 15)
        if janela(agora) and faixa != anterior:
            try:
                inicio = reservar(conectar, agora.date())
                anterior = faixa
                if inicio:
                    executar(conectar, agora.date(), inicio)
            except Exception:
                log.exception("Falha no agendador MT")
        parar.wait(30)


def iniciar(conectar):
    from .config import settings
    parar = threading.Event()
    if settings.b3_mt_ativo:
        threading.Thread(target=_laco, args=(conectar, parar), name="b3-mt", daemon=True).start()
    return parar.set
