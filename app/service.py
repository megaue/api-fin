import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import settings
from .schemas import CotacaoRequest

TZ = ZoneInfo("America/Sao_Paulo")
# nome do ativo de opção: "Opc Venda PETR4 18/12/2026 41,16 (EURO)"
_OPCAO = re.compile(r"^Opc\s+(?:Compra|Venda)\s+([A-Z0-9]+)\s", re.IGNORECASE)

SQL_ATIVOS = "SELECT id, codigo, nome FROM cotacoes.ativo WHERE codigo = ANY(%s)"
SQL_OBJETOS = "SELECT id, codigo FROM cotacoes.ativo WHERE codigo = ANY(%s)"
SQL_COTACOES = """
SELECT a.codigo, c.pregao, c.intervalo_em, c.arquivo_salvo_em,
       c.ultimo_negocio_em, c.ultimo, c.negocios,
       c.oferta_compra, c.oferta_venda, c.volume_oferta_compra, c.volume_oferta_venda,
       c.delta, c.gama, c.theta, c.vega, c.rho, c.vi_bid, c.vi_ask, c.vi_vh,
       a.strike, a.vencimento, c.dias_uteis_vencimento, c.dias_corridos_vencimento,
       c.lote_padrao, c.contratos_abertos, c.valor_intrinseco, c.valor_extrinseco, c.black_scholes
FROM cotacoes.cotacao c
JOIN cotacoes.ativo a ON a.id = c.ativo_id
WHERE c.ativo_id = ANY(%s) AND c.intervalo_em >= %s AND c.intervalo_em <= %s
ORDER BY c.intervalo_em, a.codigo
"""

# resumo por ativo, independente da janela pedida
SQL_LIQUIDEZ = """
SELECT ativo_id, MAX(ultimo_negocio_em), MAX(arquivo_salvo_em)
FROM cotacoes.cotacao WHERE ativo_id = ANY(%s) GROUP BY ativo_id
"""
# última ingestão de qualquer ativo (pelo índice de pregao, sem varrer a tabela toda)
SQL_COLETA_GERAL = """
SELECT MAX(arquivo_salvo_em) FROM cotacoes.cotacao
WHERE pregao = (SELECT MAX(pregao) FROM cotacoes.cotacao)
"""


def situacao_liquidez(ultimo_negocio, ultima_coleta, coleta_geral, limite_neg, atraso_max) -> str:
    """coleta_parada: a coleta do código está atrás da ingestão geral (problema de coleta).
    sem_negocio_recente: coleta em dia, mas o último negócio é antigo (opção sem negócios).
    Referência de tempo = última ingestão geral, para não acusar nada fora do pregão."""
    if ultima_coleta is None or (coleta_geral - ultima_coleta) > timedelta(minutes=atraso_max):
        return "coleta_parada"
    if ultimo_negocio is None or (coleta_geral - ultimo_negocio) > timedelta(minutes=limite_neg):
        return "sem_negocio_recente"
    return "negociando"


def _f(v):
    """Decimal -> float preservando zero; ausente -> None."""
    return None if v is None else float(v)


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

        resumo = {}
        coleta_geral = None
        if pedidos:
            cur.execute(SQL_LIQUIDEZ, ([i for i, _, _ in pedidos],))
            resumo = {a: (n, c) for a, n, c in cur.fetchall()}
            cur.execute(SQL_COLETA_GERAL)
            coleta_geral = cur.fetchone()[0]

    liquidez = []
    for id_, codigo, _ in sorted(pedidos, key=lambda p: req.codigos.index(p[1])):
        neg, col = resumo.get(id_, (None, None))
        liquidez.append({
            "codigo": codigo,
            "ultimo_negocio_em": iso(neg) if neg else None,
            "ultima_coleta_em": iso(col, ms=True) if col else None,
            "situacao": situacao_liquidez(neg, col, coleta_geral, settings.liquidez_limite_minutos,
                                          settings.coleta_atraso_max_minutos),
        })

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
                "book": {
                    "coletado_em": iso(salvo, ms=True),
                    "oferta_compra": _f(r[7]), "oferta_venda": _f(r[8]),
                    "volume_oferta_compra": r[9], "volume_oferta_venda": r[10],
                },
                "delta": _f(r[11]), "gama": _f(r[12]), "theta": _f(r[13]), "vega": _f(r[14]),
                "rho": _f(r[15]), "vi_bid": _f(r[16]), "vi_ask": _f(r[17]), "vi_vh": _f(r[18]),
                "strike": _f(r[19]), "vencimento": r[20].isoformat() if r[20] else None,
                "dias_uteis_vencimento": r[21], "dias_corridos_vencimento": r[22],
                "lote_padrao": r[23], "contratos_abertos": r[24],
                "valor_intrinseco": _f(r[25]), "valor_extrinseco": _f(r[26]), "black_scholes": _f(r[27]),
            }
            for r in rows
            for codigo, pregao, intervalo, salvo, ultimo_neg, ultimo, negocios in [r[:7]]
        ],
        "sem_cotacao": [c for c in req.codigos if c not in com_cotacao],
        "ultima_coleta_geral_em": iso(coleta_geral, ms=True) if coleta_geral else None,
        "liquidez": liquidez,
    }
