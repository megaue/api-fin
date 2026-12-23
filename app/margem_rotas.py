"""Rotas /v1/margem/*: estimativa de margem (proxy_hp2). Nenhuma rota move garantias nem envia ordens."""
import logging
import time
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from . import margem_dados as dados
from . import margem_servico as svc
from .analises import autenticar
from .margem import METODO, MargemError
from .margem_import import ler_equivalencias_csv, ler_limites_xlsx, ler_mt_zip

log = logging.getLogger("margem")
router = APIRouter(prefix="/v1/margem", tags=["margem"], dependencies=[Depends(autenticar)])
CONTA = "principal"
MAX_UPLOAD = 120 * 1024 * 1024


class Alteracao(BaseModel):
    ticker: str = Field(min_length=1, max_length=30)
    delta_qtd: int


class ItemGarantia(BaseModel):
    ticker: str = Field(min_length=1, max_length=30)
    qtd: int = Field(gt=0)


class GarantiasSim(BaseModel):
    modo: Literal["hipotetico"] = "hipotetico"
    substituir: bool = True
    itens: list[ItemGarantia] = []


class SimularIn(BaseModel):
    snapshot_id: str | None = None
    metodo: Literal["proxy_hp2"] = "proxy_hp2"
    data_posicao: date | None = None
    alteracoes: list[Alteracao] = []
    garantias: GarantiasSim | None = None


class GarantiaIn(BaseModel):
    ativo: str = Field(min_length=1, max_length=30)
    quantidade: int = Field(gt=0)
    valido_de: date | None = None


def _erro(e: MargemError) -> HTTPException:
    return HTTPException(422, str(e))


def _montar(cur, data_posicao: date, alteracoes=None, garantias_sim: GarantiasSim | None = None):
    """Carrega parâmetros + posição e calcula. Retorna (resultado, entradas, hashes, data_mt)."""
    datas = dados.datas_mt(cur)
    if not datas:
        raise HTTPException(503, "parâmetros de margem não importados")
    try:
        data_mt, aviso = svc.escolher_data(datas, data_posicao)
    except MargemError as e:
        raise HTTPException(503, str(e)) from e
    mt, h_mt = dados.carregar_mt(cur, data_mt)
    limites, h_lim = dados.carregar_limites(cur, data_mt)
    if not limites:
        raise HTTPException(503, "limites mensais não importados")
    equiv = dados.carregar_equivalencias(cur)
    opcoes, estr = dados.carregar_opcoes(cur)
    garantias = dados.carregar_garantias(cur, CONTA, data_posicao)
    if alteracoes:
        opcoes = svc.aplicar_alteracoes(opcoes, [a.model_dump() for a in alteracoes])
    if garantias_sim is not None:
        novas = {i.ticker.upper(): i.qtd for i in garantias_sim.itens}
        garantias = novas if garantias_sim.substituir else {**garantias, **novas}
    try:
        res = svc.calcular_conta(opcoes, garantias, estr, equiv, mt, limites, data_posicao, data_mt, aviso)
    except MargemError as e:
        raise _erro(e) from e
    entradas = {"opcoes": opcoes, "garantias": garantias, "estrategias": estr}
    return res, entradas, {**h_mt, **h_lim}, data_mt


def _conta(request: Request, data_posicao: date | None) -> dict:
    data_posicao = data_posicao or date.today()
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        res, entradas, hashes, data_mt = _montar(cur, data_posicao)
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        res["id"] = dados.gravar_resultado(cur, CONTA, "conta", data_posicao, data_mt, METODO,
                                           svc.VERSAO_CALCULO, entradas, hashes, res)
    return res


@router.get("/resumo")
def resumo(request: Request, data: date | None = None):
    r = _conta(request, data)
    chaves = ("id", "estado", "metodo", "versao_calculo", "moeda", "data_posicao", "data_base_mt", "cobertura",
              "hipoteses", "alertas", "R", "G", "L", "S", "aporte", "excedente", "uso_pct", "liquidez_modelada",
              "compensacao_travas")
    return {k: r[k] for k in chaves}


@router.get("/garantias")
def garantias(request: Request, data: date | None = None):
    r = _conta(request, data)
    return {"id": r["id"], "data_base_mt": r["data_base_mt"], "G": r["G"], "garantias": r["garantias"],
            "aviso": "garantias declaradas pelo usuário; não comprovam depósito na B3"}


@router.get("/posicoes")
def posicoes(request: Request, data: date | None = None):
    r = _conta(request, data)
    return {"id": r["id"], "data_base_mt": r["data_base_mt"], "R": r["R"], "opcoes": r["opcoes"],
            "excluidas_estrategia": r["excluidas_estrategia"]}


@router.get("/estrategias")
def estrategias():
    raise HTTPException(501, "compensação de estratégias ainda não implementada (proxy_hp2 não compensa travas)")


@router.get("/cenarios")
def cenarios():
    raise HTTPException(501, "cenários ainda não implementados")


@router.get("/historico")
def historico(request: Request, tipo: Literal["conta", "simulacao"] = "conta",
              limite: Annotated[int, Query(ge=1, le=500)] = 100):
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return {"tipo": tipo, "itens": dados.historico(cur, CONTA, tipo, limite)}


@router.post("/simular")
def simular(req: SimularIn, request: Request):
    data_posicao = req.data_posicao or date.today()
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        antes, ent0, h, data_mt = _montar(cur, data_posicao)
        depois, ent1, _, _ = _montar(cur, data_posicao, req.alteracoes, req.garantias)
    out = {"estado": depois["estado"], "metodo": METODO, "versao_calculo": svc.VERSAO_CALCULO, "moeda": "BRL",
           "snapshot_id": req.snapshot_id, "data_posicao": data_posicao.isoformat(),
           "data_base_mt": data_mt.isoformat(), "cobertura": depois["cobertura"], "hipoteses": depois["hipoteses"],
           "alertas": depois["alertas"], "antes": antes, "depois": depois, "diferenca": svc.diferenca(antes, depois)}
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        out["id"] = dados.gravar_resultado(cur, CONTA, "simulacao", data_posicao, data_mt, METODO, svc.VERSAO_CALCULO,
                                           {"requisicao": req.model_dump(mode="json"), "antes": ent0, "depois": ent1},
                                           h, out)
    return out


# ---------- importações e cadastros (gravam; não alteram nada na B3) ----------
async def _corpo(request: Request) -> bytes:
    b = await request.body()
    if not b:
        raise HTTPException(422, "corpo vazio")
    if len(b) > MAX_UPLOAD:
        raise HTTPException(413, "arquivo grande demais")
    return b


def importar_mt_bytes(write_pool, bruto: bytes, substituir: bool = False) -> dict:
    """Lê e grava o MT. ``substituir``: o novo arquivo passa a ser o único MT (os anteriores são apagados)."""
    t0 = time.monotonic()
    log.info("mt_upload_recebido bytes=%d substituir=%s", len(bruto), substituir)
    try:
        arq = ler_mt_zip(bruto)
    except MargemError as e:
        log.warning("mt_upload_rejeitado motivo=%s", e)
        raise _erro(e) from e
    log.info("mt_upload_lido data_base=%s instrumentos=%d segundos=%.1f",
             arq["data_base"], len(arq["instrumentos"]), time.monotonic() - t0)
    try:
        with write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            imp_id, nova = dados.importar(cur, "MT", arq["data_base"], arq["versao_leiaute"], arq["sha256_conteudo"],
                                          arq["sha256_arquivo"], arq["n_instrumentos"], arq["n_registros"])
            if nova:
                dados.gravar_instrumentos(cur, imp_id, arq["instrumentos"])
            removidas = dados.remover_outras_mt(cur, imp_id) if substituir else 0
    except Exception:
        log.exception("mt_upload_falhou_no_banco segundos=%.1f", time.monotonic() - t0)
        raise
    log.info("mt_upload_gravado importacao_id=%s nova=%s substituidas=%d segundos=%.1f",
             imp_id, nova, removidas, time.monotonic() - t0)
    return {"importacao_id": imp_id, "nova": nova, "data_base": arq["data_base"].isoformat(),
            "instrumentos": len(arq["instrumentos"]), "ambiguos_ignorados": arq["n_ambiguos"],
            "substituidas": removidas}


@router.post("/importacoes/mt")
async def importar_mt(request: Request, substituir: bool = False):
    """Corpo = bytes do MT{YYMMDD}.zip (application/octet-stream)."""
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(importar_mt_bytes, request.app.state.write_pool, await _corpo(request), substituir)


@router.post("/importacoes/limites")
async def importar_limites(request: Request, data_base: date):
    """Corpo = bytes do xlsx de limites; ``data_base`` = primeiro dia/ data de vigência informada."""
    bruto = await _corpo(request)
    try:
        lim = ler_limites_xlsx(bruto)
    except MargemError as e:
        raise _erro(e) from e
    from .margem_import import sha256
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        h = sha256(bruto)
        imp_id, nova = dados.importar(cur, "LIMITES", data_base, "xlsx-1", h, h, len(lim), len(lim))
        if nova:
            dados.gravar_limites(cur, imp_id, lim)
    return {"importacao_id": imp_id, "nova": nova, "data_base": data_base.isoformat(), "limites": len(lim)}


@router.post("/equivalencias")
async def importar_equivalencias(request: Request):
    """Corpo = texto do CSV ``data_base;app;b3;isin;id_instrumento_mt``."""
    bruto = await _corpo(request)
    try:
        linhas = ler_equivalencias_csv(bruto.decode("utf-8"))
    except (MargemError, UnicodeDecodeError) as e:
        raise HTTPException(422, str(e)) from e
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        n = dados.gravar_equivalencias(cur, linhas, "csv")
    return {"recebidas": len(linhas), "novas": n}


@router.put("/garantias")
def declarar(req: GarantiaIn, request: Request):
    """Declara a quantidade de um ativo dado em garantia (informação do usuário; não move nada)."""
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        dados.declarar_garantia(cur, CONTA, req.ativo.upper(), req.quantidade, req.valido_de or date.today())
    return {"ativo": req.ativo.upper(), "quantidade": req.quantidade}
