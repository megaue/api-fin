"""Strike e vencimento das opções pelo arquivo diário de cotações da B3 (COTAHIST), público e sem token.

O arquivo do dia só traz as séries negociadas naquele pregão; por isso a busca volta alguns pregões até achar todas.
"""
import io
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx

URL = "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_D{:%d%m%Y}.ZIP"
MAX_PREGOES = 5
MAX_DIAS = 12             # limite de dias corridos ao voltar por fins de semana e feriados
_OPCOES = {"070", "080"}  # tipo de mercado: opções de compra e de venda


class B3Error(Exception):
    pass


def ler_series(texto: str) -> dict[str, tuple[date, Decimal]]:
    """{código: (vencimento, strike)} das opções do arquivo (registro 01 do leiaute SeriesHistoricas)."""
    series = {}
    for l in texto.splitlines():
        if l[:2] == "01" and l[24:27] in _OPCOES:
            series[l[12:24].strip()] = (datetime.strptime(l[202:210], "%Y%m%d").date(), Decimal(l[188:201]) / 100)
    return series


def baixar(cliente: httpx.Client, pregao: date) -> dict[str, tuple[date, Decimal]] | None:
    """Séries do pregão; None se não há arquivo (feriado ou ainda não publicado)."""
    try:
        r = cliente.get(URL.format(pregao))
    except httpx.HTTPError as e:
        raise B3Error(f"sem resposta da B3 ({type(e).__name__})") from e
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise B3Error(f"a B3 respondeu HTTP {r.status_code}")
    try:
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            return ler_series(z.read(z.namelist()[0]).decode("latin-1"))
    except (zipfile.BadZipFile, IndexError, ValueError, ArithmeticError) as e:
        raise B3Error("arquivo da B3 em formato inesperado") from e


def procurar(cliente: httpx.Client, codigos: set[str], hoje: date) -> dict[str, tuple[date, Decimal]]:
    """Vencimento e strike dos códigos, do pregão mais novo para o mais antigo."""
    achados, lidos = {}, 0
    for n in range(MAX_DIAS):
        dia = hoje - timedelta(days=n)
        if lidos == MAX_PREGOES or len(achados) == len(codigos):
            break
        if dia.weekday() >= 5 or (series := baixar(cliente, dia)) is None:
            continue
        lidos += 1
        achados |= {c: series[c] for c in codigos - achados.keys() if c in series}
    return achados


def completar_cadastro(cur, series: dict[str, tuple[date, Decimal]]) -> list[str]:
    """Preenche só o que falta em cotacoes.ativo; não toca no que existe nem mistura contratos de vencimentos diferentes."""
    feitos = []
    for codigo, (vencimento, strike) in sorted(series.items()):
        cur.execute("INSERT INTO cotacoes.ativo AS a (codigo, vencimento, strike) VALUES (%s, %s, %s) "
                    "ON CONFLICT (codigo) DO UPDATE SET vencimento = EXCLUDED.vencimento, "
                    "strike = coalesce(a.strike, EXCLUDED.strike) "
                    "WHERE (a.vencimento IS NULL OR a.strike IS NULL) "
                    "AND coalesce(a.vencimento, EXCLUDED.vencimento) = EXCLUDED.vencimento RETURNING codigo",
                    (codigo, vencimento, strike))
        if cur.fetchone():
            feitos.append(codigo)
    return feitos
