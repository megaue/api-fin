"""Strike e vencimento das opções a partir do arquivo de cotações da B3 (COTAHIST).

A rotina diária baixa os arquivos; o que ela não achar é completado pelo arquivo enviado no painel. A página de cotações
históricas da B3 veda coleta automatizada: o download foi mantido por decisão do dono do projeto (24/12/2026).
"""
import io
import zipfile
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cache

import httpx

from .mais_retorno import incompletos, ler_ativos, pregao_esperado

URL = "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_D{:%d%m%Y}.ZIP"
MAX_PREGOES = 5           # o arquivo do dia só traz as séries negociadas nele; a busca volta alguns pregões
MAX_DIAS_BUSCA = 12       # dias corridos: limite ao voltar por fins de semana e feriados
MAX_UPLOAD = 120 * 1024 * 1024
MAX_DIAS = 30             # a B3 reutiliza o código em outros anos: o pregão tem de ser próximo da operação
_OPCOES = {b"070", b"080"}  # tipo de mercado: opções de compra e de venda


class B3Error(Exception):
    pass


def _data(b: bytes) -> date:
    return datetime.strptime(b.decode("ascii"), "%Y%m%d").date()


def ler_series(linhas: Iterable[bytes], referencias: dict[str, date]) -> tuple[date, dict[str, tuple[date, Decimal]]]:
    """(último pregão do arquivo, {código: (vencimento, strike)}) das séries pedidas.

    `referencias` traz a data da operação de cada código; em arquivo de mês ou ano, vale o pregão mais próximo dela.
    Lê linha a linha: o arquivo anual não cabe folgado na memória (registro 01 do leiaute SeriesHistoricas).
    """
    ultimo, achados = b"", {}
    for n, l in enumerate(linhas):
        if n == 0 and not l.startswith(b"00COTAHIST"):
            raise B3Error("este não é o arquivo de cotações históricas da B3 (COTAHIST)")
        if l[:2] != b"01":
            continue
        ultimo = max(ultimo, l[2:10])
        if l[24:27] not in _OPCOES or (codigo := l[12:24].decode("latin-1").strip()) not in referencias:
            continue
        try:
            pregao, vencimento, strike = _data(l[2:10]), _data(l[202:210]), Decimal(l[188:201].decode("ascii")) / 100
        except (ValueError, ArithmeticError) as e:
            raise B3Error("arquivo da B3 em formato inesperado") from e
        distancia = abs((pregao - referencias[codigo]).days)
        if distancia > MAX_DIAS or vencimento < referencias[codigo] or strike <= 0:
            continue
        if codigo not in achados or distancia < achados[codigo][0]:
            achados[codigo] = (distancia, vencimento, strike)
    if not ultimo:
        raise B3Error("o arquivo não traz cotações")
    try:
        return _data(ultimo), {c: (v, s) for c, (_, v, s) in achados.items()}
    except ValueError as e:
        raise B3Error("arquivo da B3 em formato inesperado") from e


def ler_arquivo(bruto: bytes, referencias: dict[str, date]) -> tuple[date, dict[str, tuple[date, Decimal]]]:
    """Aceita o ZIP como a B3 entrega ou o TXT de dentro dele."""
    if not bruto.startswith(b"PK"):
        return ler_series(io.BytesIO(bruto), referencias)
    try:
        with zipfile.ZipFile(io.BytesIO(bruto)) as z:
            nomes = [n for n in z.namelist() if n.upper().endswith(".TXT")]
            if len(nomes) != 1:
                raise B3Error("este não é o arquivo de cotações históricas da B3 (COTAHIST)")
            with z.open(nomes[0]) as f:
                return ler_series(f, referencias)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError) as e:
        raise B3Error("não foi possível abrir o ZIP") from e


def baixar(cliente: httpx.Client, pregao: date) -> bytes | None:
    """ZIP do pregão; None se não há arquivo (feriado ou ainda não publicado)."""
    try:
        r = cliente.get(URL.format(pregao))
    except httpx.HTTPError as e:
        raise B3Error(f"sem resposta da B3 ({type(e).__name__})") from e
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise B3Error(f"a B3 respondeu HTTP {r.status_code}")
    return r.content


def procurar(baixar_dia, referencias: dict[str, date], hoje: date) -> dict[str, tuple[date, Decimal]]:
    """Vencimento e strike das séries, do pregão mais novo para o mais antigo, até achar todas."""
    achados, lidos = {}, 0
    for n in range(MAX_DIAS_BUSCA):
        faltam = {c: d for c, d in referencias.items() if c not in achados}
        if lidos == MAX_PREGOES or not faltam:
            break
        dia = hoje - timedelta(days=n)
        if dia.weekday() >= 5 or (bruto := baixar_dia(dia)) is None:
            continue
        lidos += 1
        achados |= ler_arquivo(bruto, faltam)[1]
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


def pendentes(conectar, hoje: date) -> list[dict]:
    """Opções sem strike ou vencimento e o pregão do arquivo que as resolve: o da operação, se já encerrada."""
    return [{"codigo": a["codigo"], "falta": a["falta"], "encerrada": a["so_encerrada"], "negociada_em": a["negociada_em"],
             "pregao": a["negociada_em"] if a["so_encerrada"] else pregao_esperado(hoje)}
            for a in incompletos(ler_ativos(conectar), hoje)]


def completar_pela_b3(conectar, hoje: date, transporte=None) -> list[str]:
    """Baixa os arquivos e completa toda série sem strike ou vencimento, sem limite de idade.

    Série aberta ou sem operação: pregões recentes. Operação encerrada, ou aberta que não negociou há pouco: o pregão da
    própria operação, em que a série com certeza negociou.
    """
    faltam = pendentes(conectar, hoje)
    if not faltam:
        return []
    with httpx.Client(timeout=60, transport=transporte) as cliente:
        baixar_dia = cache(lambda dia: baixar(cliente, dia))  # um pedido por arquivo
        series = procurar(baixar_dia, {p["codigo"]: p["pregao"] for p in faltam if not p["encerrada"]}, hoje)
        por_dia: dict[date, dict[str, date]] = {}
        for p in faltam:
            if p["codigo"] not in series and p["negociada_em"]:
                por_dia.setdefault(p["negociada_em"], {})[p["codigo"]] = p["negociada_em"]
        for dia, referencias in sorted(por_dia.items(), reverse=True):
            if (bruto := baixar_dia(dia)) is not None:
                series |= ler_arquivo(bruto, referencias)[1]
    with conectar() as conn, conn.cursor() as cur:
        return completar_cadastro(cur, series)


def importar(conectar, bruto: bytes, hoje: date) -> dict:
    faltam = pendentes(conectar, hoje)
    pregao, series = ler_arquivo(bruto, {p["codigo"]: p["pregao"] for p in faltam})
    with conectar() as conn, conn.cursor() as cur:
        feitos = completar_cadastro(cur, series)
    return {"pregao": pregao, "completados": [{"codigo": c, "vencimento": series[c][0], "strike": series[c][1]} for c in feitos],
            "pendentes": pendentes(conectar, hoje)}
