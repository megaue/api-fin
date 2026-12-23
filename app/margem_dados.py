"""Acesso ao banco da margem (cursor com ``dict_row``). Sem regra de negócio: só leitura/gravação."""
import json
import uuid
from datetime import date
from decimal import Decimal

from psycopg.types.json import Jsonb

from .margem import Instrumento
from .posicoes import SQL_EXPO_OPS


def datas_mt(cur) -> list[date]:
    cur.execute("SELECT DISTINCT data_base FROM cotacoes.margem_importacao WHERE fonte = 'MT'")
    return [r["data_base"] for r in cur.fetchall()]


def _importacao(cur, fonte: str, data_base: date) -> dict | None:
    cur.execute("SELECT id, sha256_conteudo, versao_leiaute FROM cotacoes.margem_importacao "
                "WHERE fonte = %s AND data_base = %s ORDER BY criado_em DESC, id DESC LIMIT 1", (fonte, data_base))
    return cur.fetchone()


def carregar_mt(cur, data_base: date) -> tuple[dict[str, Instrumento], dict]:
    imp = _importacao(cur, "MT", data_base)
    if imp is None:
        return {}, {}
    cur.execute("SELECT codigo, id_mt, origem, preco, compra, venda, cred_phi1, cred_phi2 "
                "FROM cotacoes.margem_instrumento WHERE importacao_id = %s", (imp["id"],))
    mt = {r["codigo"]: Instrumento(r["id_mt"], r["origem"], r["preco"], r["codigo"], r["compra"], r["venda"],
                                   r["cred_phi1"], r["cred_phi2"]) for r in cur.fetchall()}
    return mt, {"MT": imp["sha256_conteudo"]}


def ids_mt(cur, data_base: date, codigos: list[str]) -> dict[str, str]:
    """código -> id_mt dos ``codigos`` que existem no MT da ``data_base`` (sem carregar o arquivo inteiro)."""
    imp = _importacao(cur, "MT", data_base)
    if imp is None:
        return {}
    cur.execute("SELECT codigo, id_mt FROM cotacoes.margem_instrumento WHERE importacao_id = %s AND codigo = ANY(%s)",
                (imp["id"], codigos))
    return {r["codigo"]: r["id_mt"] for r in cur.fetchall()}


def carregar_limites(cur, data_base: date) -> tuple[dict[str, dict], dict]:
    """Limites mensais mais recentes com data-base ≤ ``data_base``."""
    cur.execute("SELECT id, data_base, sha256_conteudo FROM cotacoes.margem_importacao "
                "WHERE fonte = 'LIMITES' AND data_base <= %s ORDER BY data_base DESC, id DESC LIMIT 1", (data_base,))
    imp = cur.fetchone()
    if imp is None:
        return {}, {}
    cur.execute("SELECT codigo, isin, limite FROM cotacoes.margem_limite WHERE importacao_id = %s", (imp["id"],))
    return ({r["codigo"]: {"isin": r["isin"], "limite": r["limite"]} for r in cur.fetchall()},
            {"LIMITES": imp["sha256_conteudo"], "LIMITES_data_base": imp["data_base"].isoformat()})


def carregar_equivalencias(cur) -> list[dict]:
    cur.execute("SELECT app, b3, isin, id_mt, valido_de, valido_ate FROM cotacoes.margem_equivalencia")
    return cur.fetchall()


def carregar_garantias(cur, conta: str, data: date) -> dict[str, int]:
    """Última declaração (valido_de ≤ data) por ativo."""
    cur.execute("SELECT DISTINCT ON (ativo) ativo, quantidade FROM cotacoes.margem_garantia "
                "WHERE conta = %s AND valido_de <= %s ORDER BY ativo, valido_de DESC", (conta, data))
    return {r["ativo"]: int(r["quantidade"]) for r in cur.fetchall()}


def carregar_opcoes(cur) -> tuple[dict[str, int], dict[str, int]]:
    """(líquido por série, série -> id da estratégia aberta). Compra +q, venda −q."""
    cur.execute(SQL_EXPO_OPS)
    ops = cur.fetchall()
    cur.execute("SELECT id FROM cotacoes.vw_estrategia_opcao WHERE situacao = 'Em aberto'")
    abertas = {r["id"] for r in cur.fetchall()}
    liquido: dict[str, int] = {}
    estr: dict[str, int] = {}
    for o in ops:
        q = int(Decimal(o["quantidade"]))
        liquido[o["serie"]] = liquido.get(o["serie"], 0) + (q if o["lado"] == "Compra" else -q)
        if o["estrategia_id"] in abertas:
            estr[o["serie"]] = o["estrategia_id"]
    return {k: v for k, v in liquido.items() if v != 0}, estr


# ---------- importação (idempotente) ----------
def importar(cur, fonte: str, data_base: date, versao: str, sha_conteudo: str, sha_arquivo: str,
             n_instr: int, n_reg: int) -> tuple[int, bool]:
    """Cria a importação. Retorna (id, nova). Repetir os mesmos bytes não duplica."""
    cur.execute("INSERT INTO cotacoes.margem_importacao (fonte, data_base, versao_leiaute, sha256_conteudo, "
                "sha256_arquivo, n_instrumentos, n_registros) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT ON CONSTRAINT margem_importacao_uk DO NOTHING RETURNING id",
                (fonte, data_base, versao, sha_conteudo, sha_arquivo, n_instr, n_reg))
    r = cur.fetchone()
    if r:
        return r["id"], True
    cur.execute("SELECT id FROM cotacoes.margem_importacao WHERE fonte=%s AND data_base=%s AND versao_leiaute=%s "
                "AND sha256_conteudo=%s", (fonte, data_base, versao, sha_conteudo))
    return cur.fetchone()["id"], False


def remover_outras_mt(cur, manter_id: int) -> int:
    """Substituição: apaga as demais importações MT (instrumentos saem em cascata). Retorna quantas saíram."""
    cur.execute("DELETE FROM cotacoes.margem_importacao WHERE fonte = 'MT' AND id <> %s", (manter_id,))
    return cur.rowcount


def gravar_instrumentos(cur, imp_id: int, instrumentos: dict[str, Instrumento]) -> None:
    cur.executemany(
        "INSERT INTO cotacoes.margem_instrumento (importacao_id, codigo, id_mt, origem, preco, compra, venda, "
        "cred_phi1, cred_phi2) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [(imp_id, c, i.id, i.origem, i.preco, i.compra, i.venda, i.cred_phi1, i.cred_phi2)
         for c, i in instrumentos.items()])


def gravar_limites(cur, imp_id: int, limites: dict[str, dict]) -> None:
    cur.executemany("INSERT INTO cotacoes.margem_limite (importacao_id, codigo, isin, limite) VALUES (%s,%s,%s,%s)",
                    [(imp_id, c, v["isin"], v["limite"]) for c, v in limites.items()])


def gravar_equivalencias(cur, linhas: list[dict], fonte: str) -> int:
    n = 0
    for e in linhas:
        cur.execute("INSERT INTO cotacoes.margem_equivalencia (app, b3, isin, id_mt, valido_de, fonte) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT ON CONSTRAINT margem_equivalencia_uk DO NOTHING",
                    (e["app"], e["b3"], e["isin"], e["id_mt"], e["valido_de"], fonte))
        n += cur.rowcount
    return n


def declarar_garantia(cur, conta: str, ativo: str, quantidade: int, valido_de: date) -> None:
    cur.execute("INSERT INTO cotacoes.margem_garantia (conta, ativo, quantidade, valido_de) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT ON CONSTRAINT margem_garantia_uk DO UPDATE SET quantidade = EXCLUDED.quantidade",
                (conta, ativo, quantidade, valido_de))


# ---------- resultados / auditoria ----------
def gravar_resultado(cur, conta: str, tipo: str, data_posicao: date, data_mt: date, metodo: str, versao: str,
                     entradas: dict, hashes: dict, resultado: dict) -> str:
    rid = str(uuid.uuid4())
    cur.execute("INSERT INTO cotacoes.margem_resultado (id, conta, tipo, data_posicao, data_base_mt, metodo, "
                "versao_calculo, entradas, hashes_fontes, resultado) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (rid, conta, tipo, data_posicao, data_mt, metodo, versao,
                 Jsonb(json.loads(json.dumps(entradas, default=str))), Jsonb(hashes),
                 Jsonb(json.loads(json.dumps(resultado, default=str)))))
    return rid


def historico(cur, conta: str, tipo: str, limite: int) -> list[dict]:
    cur.execute("SELECT id, data_posicao, data_base_mt, metodo, versao_calculo, criado_em, "
                "resultado->>'R' AS r, resultado->>'G' AS g, resultado->>'S' AS s, "
                "resultado->>'aporte' AS aporte, resultado->>'uso_pct' AS uso_pct "
                "FROM cotacoes.margem_resultado WHERE conta = %s AND tipo = %s "
                "ORDER BY data_posicao DESC, criado_em DESC LIMIT %s", (conta, tipo, limite))
    return cur.fetchall()
