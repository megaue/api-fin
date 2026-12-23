"""Atualização diária: strike e vencimento pela B3 e fechamento pela Mais Retorno, complementar à coleta intradiária.

A Mais Retorno (developers.maisretorno.com) traz só o fechamento, com um pregão de atraso, e não publica strike nem vencimento de
opções (ver b3_cotahist). Cada código custa um crédito do plano; por isso a fila só tem opções sem preço na coleta, começa pelas que não têm preço nenhum e tem limite por execução.

Uso: python -m app.mais_retorno [--limite N] [--simular]
"""
import argparse
import json
import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
from psycopg.rows import dict_row

from .b3_cotahist import B3Error, completar_cadastro, procurar
from .config import settings

log = logging.getLogger("mais_retorno")
TZ = ZoneInfo("America/Sao_Paulo")
FONTE = "mais_retorno"
JANELA_DIAS = 10          # cobre feriados; curta porque a B3 reutiliza o código da opção em outros anos
ESPERA_SEM_PRECO = timedelta(days=7)
_SERIE_OPCAO = re.compile(r"^[A-Z][A-Z0-9]{3}[A-X]\d{1,4}(W\d)?$")


class MaisRetornoError(Exception):
    """Falha que interrompe a execução inteira (token, créditos, serviço fora)."""


SQL_FILA = """
WITH carteira AS (
    SELECT serie AS codigo FROM cotacoes.operacao_opcao WHERE desfecho IS NULL
), codigos AS (
    SELECT codigo, bool_or(em_carteira) AS em_carteira, bool_or(encerrada) AND NOT bool_or(em_carteira) AS so_encerrada
    FROM (
        SELECT codigo, true AS em_carteira, false AS encerrada FROM carteira
        UNION ALL SELECT codigo, false, false FROM cotacoes.ativo
        -- só as recentes: a B3 reutiliza o código e uma série antiga receberia o vencimento de outro contrato
        UNION ALL SELECT serie, false, true FROM cotacoes.operacao_opcao o
        WHERE desfecho IS NOT NULL
          AND (data_desfecho >= current_date - 12 OR EXISTS (SELECT 1 FROM cotacoes.ativo a WHERE a.codigo = o.serie))) t
    GROUP BY codigo
)
SELECT k.codigo, k.em_carteira, k.so_encerrada, a.strike, a.vencimento, q.situacao, q.consultado_em,
       EXISTS (SELECT 1 FROM cotacoes.cotacao c WHERE c.ativo_id = a.id) AS na_coleta,
       (SELECT max(f.pregao) FROM cotacoes.cotacao_fechamento f WHERE f.codigo = k.codigo) AS ultimo_pregao
FROM codigos k
LEFT JOIN cotacoes.ativo a ON a.codigo = k.codigo
LEFT JOIN cotacoes.cotacao_consulta q ON q.codigo = k.codigo
"""


def pregao_esperado(hoje: date) -> date:
    """Dia útil anterior: o mais recente que a API costuma ter. Não conhece feriados."""
    d = hoje - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def campos_faltantes(a: dict) -> list[str]:
    if not _SERIE_OPCAO.match(a["codigo"]):
        return []
    return [c for c in ("strike", "vencimento") if a[c] is None]


def montar_fila(ativos: list[dict], agora: datetime) -> list[dict]:
    """Opções a consultar, em ordem: sem preço nenhum, cadastro incompleto e fechamento antigo; em cada grupo, a carteira antes.

    Só entram opções sem preço na coleta intradiária; as que só têm o fechamento daqui continuam entrando, para o preço
    não ficar parado. Fora da fila: opção só de operação encerrada (interessa o cadastro, não o preço), opção vencida, preço já em dia e código já consultado hoje. O que a fonte não tem, ou não
    negocia e está fora da carteira, espera alguns dias para não gastar crédito à toa.
    """
    hoje = agora.astimezone(TZ).date()
    esperado = pregao_esperado(hoje)
    fila = []
    for a in ativos:
        if a["na_coleta"] or a["so_encerrada"] or not _SERIE_OPCAO.match(a["codigo"]):
            continue
        if a["vencimento"] is not None and a["vencimento"] < hoje:
            continue
        if a["ultimo_pregao"] is not None and a["ultimo_pregao"] >= esperado:
            continue
        if a["consultado_em"] is not None:
            if a["consultado_em"].astimezone(TZ).date() == hoje:
                continue
            espera = a["situacao"] == "nao_encontrado" or (a["situacao"] == "sem_negocio" and not a["em_carteira"])
            if espera and agora - a["consultado_em"] < ESPERA_SEM_PRECO:
                continue
        grupo = 0 if a["ultimo_pregao"] is None else 1 if campos_faltantes(a) else 2
        fila.append((grupo, not a["em_carteira"], a["ultimo_pregao"] or date.min, a["codigo"], a))
    return [f[-1] for f in sorted(fila, key=lambda f: f[:4])]


def buscar_fechamentos(cliente: httpx.Client, codigo: str, inicio: date) -> list[tuple[date, Decimal]] | None:
    """Fechamentos sem ajuste desde `inicio`; None se a fonte não tem o código."""
    try:
        r = cliente.get(f"/quotes/{codigo.lower()}:b3", params={"start_date": inicio.isoformat(), "adjusted": "false"})
    except httpx.HTTPError as e:
        raise MaisRetornoError(f"sem resposta da Mais Retorno ({type(e).__name__})") from e
    if r.status_code == 404:
        return None
    if r.status_code in (401, 403):
        raise MaisRetornoError(f"token recusado pela Mais Retorno (HTTP {r.status_code})")
    if r.status_code == 429:
        raise MaisRetornoError("créditos do plano ou limite de requisições da Mais Retorno esgotados (HTTP 429)")
    if r.status_code != 200:
        raise MaisRetornoError(f"a Mais Retorno respondeu HTTP {r.status_code}")
    try:
        cotacoes = json.loads(r.text, parse_float=Decimal)["quotes"]
        return [(date.fromisoformat(q["d"]), Decimal(q["c"])) for q in cotacoes if q["c"]]
    except (ValueError, KeyError, TypeError) as e:
        raise MaisRetornoError("resposta da Mais Retorno em formato inesperado") from e


def gravar(cur, codigo: str, fechamentos: list[tuple[date, Decimal]] | None) -> str:
    situacao = "nao_encontrado" if fechamentos is None else "ok" if fechamentos else "sem_negocio"
    if fechamentos:
        cur.executemany("INSERT INTO cotacoes.cotacao_fechamento (codigo, pregao, fechamento, fonte) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (codigo, pregao) DO UPDATE SET "
                        "fechamento = EXCLUDED.fechamento, fonte = EXCLUDED.fonte, gravado_em = now()",
                        [(codigo, d, v, FONTE) for d, v in fechamentos])
    cur.execute("INSERT INTO cotacoes.cotacao_consulta (codigo, situacao) VALUES (%s, %s) ON CONFLICT (codigo) DO UPDATE "
                "SET situacao = EXCLUDED.situacao, consultado_em = now()", (codigo, situacao))
    return situacao


def _ler_ativos(conectar) -> list[dict]:
    with conectar() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(SQL_FILA)
        return cur.fetchall()


def _incompletos(ativos: list[dict], hoje: date) -> list[dict]:
    return [{"codigo": a["codigo"], "falta": f} for a in sorted(ativos, key=lambda a: a["codigo"])
            if (a["vencimento"] is None or a["vencimento"] >= hoje) and (f := campos_faltantes(a))]


def atualizar(conectar, limite: int | None = None, simular: bool = False, transporte=None) -> dict:
    """Completa o cadastro das opções (B3) e busca o fechamento de até `limite` códigos da fila (Mais Retorno).

    `conectar()` abre um contexto de conexão. Cada código é gravado na hora: uma falha no meio não perde o que já foi
    pago em créditos. Falha na B3 não impede a atualização dos preços.
    """
    if not settings.mais_retorno_token:
        raise MaisRetornoError("defina MAIS_RETORNO_TOKEN")
    agora = datetime.now(TZ)
    hoje = agora.date()
    limite = settings.mais_retorno_limite if limite is None else limite
    ativos = _ler_ativos(conectar)
    res = {"cadastro_completado": [], "atualizados": [], "sem_negocio": [], "nao_encontrados": [], "erros": []}
    if simular:
        fila = montar_fila(ativos, agora)
        return res | {"simulacao": [a["codigo"] for a in fila[:limite]], "restantes": len(fila[limite:]),
                      "cadastro_incompleto": _incompletos(ativos, hoje)}

    if faltam := {i["codigo"] for i in _incompletos(ativos, hoje)}:
        try:
            with httpx.Client(timeout=60, transport=transporte) as cliente:
                series = procurar(cliente, faltam, hoje)
            with conectar() as conn, conn.cursor() as cur:
                res["cadastro_completado"] = completar_cadastro(cur, series)
            ativos = _ler_ativos(conectar)  # série que se revelou vencida sai da fila
        except B3Error as e:
            log.warning("b3_cadastro_falhou motivo=%s", e)
            res["erros"].append(str(e))

    fila = montar_fila(ativos, agora)
    destino = {"ok": "atualizados", "sem_negocio": "sem_negocio", "nao_encontrado": "nao_encontrados"}
    feitos = 0
    with httpx.Client(base_url=settings.mais_retorno_url, headers={"X-Api-Key": settings.mais_retorno_token},
                      timeout=20, transport=transporte) as cliente:
        for a in fila[:limite]:
            try:
                fechamentos = buscar_fechamentos(cliente, a["codigo"], hoje - timedelta(days=JANELA_DIAS))
            except MaisRetornoError as e:
                log.warning("mais_retorno_interrompida codigo=%s motivo=%s", a["codigo"], e)
                res["erros"].append(str(e))
                break
            with conectar() as conn, conn.cursor() as cur:
                res[destino[gravar(cur, a["codigo"], fechamentos)]].append(a["codigo"])
            feitos += 1
    return res | {"restantes": len(fila) - feitos, "cadastro_incompleto": _incompletos(ativos, hoje)}


def main():
    import psycopg

    p = argparse.ArgumentParser(description="Completa strike/vencimento (B3) e atualiza o fechamento (Mais Retorno)")
    p.add_argument("--limite", type=int, help="máximo de códigos (1 crédito cada)")
    p.add_argument("--simular", action="store_true", help="só mostra a fila; não consulta a B3 nem a API e não grava")
    a = p.parse_args()
    try:
        r = atualizar(lambda: psycopg.connect(settings.database_url, connect_timeout=10), a.limite, a.simular)
    except MaisRetornoError as e:
        raise SystemExit(f"erro: {e}")
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if r["erros"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
