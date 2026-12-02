import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .schemas import CotacaoRequest

TZ = ZoneInfo("America/Sao_Paulo")
# nome do ativo de opção: "Opc Venda PETR4 18/12/2026 41,16 (EURO)"
_OPCAO = re.compile(r"^Opc\s+(?:Compra|Venda)\s+([A-Z0-9]+)\s", re.IGNORECASE)

SQL_ATIVOS = "SELECT id, codigo, nome FROM cotacoes.ativo WHERE codigo = ANY(%s)"
SQL_OBJETOS = "SELECT id, codigo FROM cotacoes.ativo WHERE codigo = ANY(%s)"
SQL_COTACOES = """
SELECT a.codigo, c.pregao, c.intervalo_em, c.arquivo_salvo_em,
       c.ultimo_negocio_em, c.ultimo, c.negocios
FROM cotacoes.cotacao c
JOIN cotacoes.ativo a ON a.id = c.ativo_id
WHERE c.ativo_id = ANY(%s) AND c.intervalo_em >= %s AND c.intervalo_em <= %s
ORDER BY c.intervalo_em, a.codigo
"""


def ativo_objeto(nome: str | None) -> str | None:
    m = _OPCAO.match(nome or "")
    return m.group(1).upper() if m else None


def resolver_periodo(req: CotacaoRequest, agora: datetime | None = None):
    p = req.periodo
    if p.ultimos_minutos is not None:
        fim = (agora or datetime.now(timezone.utc)).astimezone(TZ)
        return fim - timedelta(minutes=p.ultimos_minutos), fim
    return p.inicio.astimezone(TZ), p.fim.astimezone(TZ)


def iso(dt: datetime, ms: bool = False) -> str:
    return dt.astimezone(TZ).isoformat(timespec="milliseconds" if ms else "seconds")


def consultar(conn, req: CotacaoRequest, inicio: datetime, fim: datetime) -> dict:
    with conn.cursor() as cur:
        cur.execute(SQL_ATIVOS, (req.codigos,))
        pedidos = cur.fetchall()
        ids = {codigo: id_ for id_, codigo, _ in pedidos}

        # opções trazem também o ativo-objeto (ex.: PETRX429 -> PETR4)
        objetos = {o for _, _, nome in pedidos if (o := ativo_objeto(nome))} - set(ids)
        if objetos:
            cur.execute(SQL_OBJETOS, (sorted(objetos),))
            ids.update({codigo: id_ for id_, codigo in cur.fetchall()})

        rows = []
        if ids:
            cur.execute(SQL_COTACOES, (list(ids.values()), inicio, fim))
            rows = cur.fetchall()

    com_cotacao = {r[0] for r in rows}
    return {
        "periodo": {"inicio": iso(inicio), "fim": iso(fim)},
        "cotacoes": [
            {
                "codigo": codigo,
                "pregao": pregao.isoformat() if pregao else None,
                "intervalo_em": iso(intervalo),
                "arquivo_salvo_em": iso(salvo, ms=True),
                "ultimo_negocio_em": iso(ultimo_neg),
                "ultimo": float(ultimo),
                "negocios": negocios,
                "book": None,
            }
            for codigo, pregao, intervalo, salvo, ultimo_neg, ultimo, negocios in rows
        ],
        "sem_cotacao": [c for c in req.codigos if c not in com_cotacao],
    }
