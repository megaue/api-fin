"""Leitura de nota de negociação em PDF (leiaute SINACOR, usado pela Clear) e preparo das operações de opções e ações à vista.

Só funções puras: nada aqui acessa o banco. Dados pessoais da nota (nome, CPF, endereço) não são extraídos.
A nota não informa se um negócio abre ou encerra posição; isso é decidido na prévia (ver nota_importacao.py).
"""
import io
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from pypdf import PdfReader
from pypdf.errors import PyPdfError

_CENT = Decimal("0.01")
_ZERO = Decimal(0)
MAX_PAGINAS = 50
FERIADOS_FIXOS = {(1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (11, 20), (12, 24), (12, 25), (12, 31)}


class NotaError(ValueError):
    """Nota que não dá para importar; a mensagem vai para a tela."""


_NUM = r"\d[\d.]*,\d+"
_NEGOCIO = re.compile(
    r"(?:\d-?\s*BOVESPA|B3 RV LISTADO)\s*(?P<cv>[CV])\s*"
    r"(?P<mercado>OPCAO DE COMPRA|OPCAO DE VENDA|EXERC\w* OPC\w*(?: DE)? (?:COMPRA|VENDA)|VISTA|FRACIONARIO|TERMO|[A-Z]+)"
    rf"\s*(?P<prazo>\d{{2}}/\d{{2}})?\s*(?P<titulo>.*?)\s+(?P<qtd>\d[\d.]*)\s+(?P<preco>{_NUM})\s+(?P<valor>{_NUM})\s*(?P<dc>[CD])\s*$")
_INICIO_NEGOCIO = re.compile(r"^\s*(?:\S\s+)?(?:\d-?\s*BOVESPA|B3 RV LISTADO)\s*[CV]", re.M)
_TITULO_OPCAO = re.compile(rf"^(?P<serie>[A-Z][A-Z0-9]{{3}}[A-X][A-Z0-9]*)\s+(?P<classe>(?:\S+\s+)*?)(?P<strike>{_NUM})(?P<resto>.*)$")
_OBS_DAY_TRADE = re.compile(r"^(?=.*D)[@#28ABCDFHILPTXY]+$")  # exclui marcas do papel, como ED e NM
_OBS = re.compile(r"^[@#28ABCDFHILPTXY]+$")
_CODIGO = re.compile(r"^[A-Z][A-Z0-9]{3}\d{1,2}$")
# classe do papel na nota -> final do código de negociação
SUFIXOS = {"ON": "3", "PN": "4", "PNA": "5", "PNB": "6", "UNT": "11", "CI": "11"}
# ETFs de Tesouro Selic que o usuário controla em Renda fixa, não em Ações
_RENDA_FIXA = re.compile(r"\b(LFTS|LFTB)\s*F?11\b")  # na nota: 'INVESTO LFTS F11'
_INICIO_FUTURO = re.compile(r"^\s*[CV]\s*[A-Z0-9]{3}\s[FGHJKMNQUVXZ]\d{2}\b")
_NEGOCIO_FUTURO = re.compile(
    r"^\s*(?P<cv>[CV])\s*(?P<mercadoria>[A-Z0-9]{3}\s[FGHJKMNQUVXZ]\d{2})\s+(?P<venc>\d{2}/\d{2}/\d{4})\s+(?P<qtd>\d[\d.]*)\s+"
    rf"(?P<preco>{_NUM})\s+(?P<tipo>[A-Z][A-Z .]*?)\s+(?P<valor>{_NUM})\s*(?P<dc>[CD])\s+{_NUM}\s*$")
_CABECALHO = re.compile(r"Nr\. ?nota\s+Folha\s+Data preg[ãa]o\s+(\d[\d.]*)\s+\d+\s+(\d{2}/\d{2}/\d{4})")
_CNPJ = re.compile(r"\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}")  # o primeiro da página é o da corretora
_CORRETORA = re.compile(r"^\s*(.*?\b(?:CTVM|CCTVM|DTVM|CORRETORA)\b.*?)\s*$", re.M)
_LIQUIDO = re.compile(rf"L[íi]quido para\s+(\d{{2}}/\d{{2}}/\d{{4}})\s+({_NUM})\s*([CD])?")
_IRRF_DT = re.compile(rf"IRRF Day Trade:\s*Base\s*R\$\s*{_NUM}\s*Proje[çc][ãa]o\s*R\$\s*({_NUM})", re.I)
_IRRF_OP = re.compile(rf"I\.R\.R\.F\. s/ opera[çc][õo]es, base\s*R\$\s*{_NUM}\s+({_NUM})")
_TAXAS = ("Taxa de liquidação", "Taxa de Registro", "Taxa de termo/opções", "Taxa A.N.A.", "Emolumentos",
          "Taxa de Transf. de Ativos", "Taxa Operacional", "Corretagem", "Execução", "Taxa de Custódia", "Impostos",
          "ISS", "Outros")


def _dec(s: str) -> Decimal:
    return Decimal(s.replace(".", "").replace(",", "."))


def _data(s: str) -> date:
    return datetime.strptime(s, "%d/%m/%Y").date()


def _paginas(pdf: bytes, senha: str | None) -> list[tuple[str, str]]:
    """Texto corrido e texto com leiaute de cada página. A senha só abre o arquivo; não é guardada."""
    try:
        leitor = PdfReader(io.BytesIO(pdf))
        if leitor.is_encrypted and not leitor.decrypt(senha or ""):
            raise NotaError("senha incorreta para este PDF" if senha else "este PDF é protegido: informe a senha")
        if len(leitor.pages) > MAX_PAGINAS:
            raise NotaError(f"PDF com mais de {MAX_PAGINAS} páginas")
        return [(p.extract_text() or "", p.extract_text(extraction_mode="layout") or "") for p in leitor.pages]
    except NotaError:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, IndexError, OSError) as e:
        raise NotaError("não foi possível ler o arquivo: confira se é um PDF válido") from e


def titulo_acao(titulo: str) -> tuple[str, bool]:
    """Separa o nome do papel das marcas da nota: 'VALE ON NM D#' -> ('VALE ON', True). O segundo é o day trade."""
    partes = titulo.split()
    fim = next((i for i, x in enumerate(partes) if i and x in SUFIXOS), None)
    if fim is None:  # sem classe conhecida: só tira as observações do final
        nome = partes[:1] + [x for x in partes[1:] if not _OBS.match(x)]
        marcas = partes[1:]
    else:
        nome, marcas = partes[:fim + 1], partes[fim + 1:]
    return " ".join(nome), any(_OBS_DAY_TRADE.match(x) for x in marcas)


def codigo_provavel(nome: str) -> str | None:
    """Código escrito no próprio nome, ou 4 letras + final da classe ('VALE ON' -> VALE3). É só um palpite."""
    partes = nome.split()
    achado = next((x for x in partes if _CODIGO.match(x)), None)
    if not achado and len(partes) > 1 and re.match(r"^F\d{2}$", partes[-1]) and re.match(r"^[A-Z]{4}$", partes[-2]):
        achado = partes[-2] + partes[-1][1:]  # ETF: 'INVESTO LFTS F11' -> LFTS11
    if achado or not partes or partes[-1] not in SUFIXOS or len(partes[0]) < 4:
        return achado
    return partes[0][:4] + SUFIXOS[partes[-1]]


def vencimento_provavel(serie: str, mes: str | None) -> date | None:
    """Sexta-feira do vencimento: a terceira do mês ou, nas semanais, a do número depois do W. Recua em feriado fixo."""
    if not mes:
        return None
    m, a = int(mes[:2]), 2000 + int(mes[3:])
    semana = re.search(r"W([1-5])E?$", serie)
    n = int(semana[1]) if semana else 3
    primeiro = date(a, m, 1)
    d = primeiro + timedelta(days=(4 - primeiro.weekday()) % 7 + 7 * (n - 1))
    while d.weekday() > 4 or (d.month, d.day) in FERIADOS_FIXOS:
        d -= timedelta(days=1)
    return d if d.month == m else None


def ler_negocios(texto: str) -> list[dict]:
    """Uma entrada por linha de negócio. Linha de negócio não reconhecida é erro, para nunca importar pela metade."""
    out = []
    for linha in texto.splitlines():
        if not _INICIO_NEGOCIO.match(linha):
            continue
        m = _NEGOCIO.search(linha)
        if not m:
            raise NotaError("há uma linha de negócio em formato não reconhecido: " + " ".join(linha.split()))
        n = {"cv": m["cv"], "mercado": m["mercado"], "titulo": " ".join(m["titulo"].split()),
             "quantidade": _dec(m["qtd"]), "preco": _dec(m["preco"]), "valor": _dec(m["valor"]),
             "classe": {"OPCAO DE COMPRA": "opcao", "OPCAO DE VENDA": "opcao", "VISTA": "acao",
                        "FRACIONARIO": "acao"}.get(m["mercado"])}
        if n["classe"] == "acao":
            n["papel"], n["day_trade"] = titulo_acao(n["titulo"])
            if n["papel"].startswith("FII "):
                n["classe"] = "fii"  # fora do controle do painel, a pedido do usuário
            elif rf := _RENDA_FIXA.search(n["titulo"]):  # no título: LFTB parece marca de observação para titulo_acao
                n |= {"classe": "rf", "papel": rf[1] + "11"}
        if n["classe"] == "opcao":
            t = _TITULO_OPCAO.match(n["titulo"])
            if not t:
                raise NotaError("não reconheci a série da opção em: " + n["titulo"])
            classe = next((SUFIXOS[x] for x in t["classe"].split() if x in SUFIXOS), None)
            n |= {"papel": t["serie"], "serie": t["serie"], "objeto": t["serie"][:4] + classe if classe else None,
                  "tipo": "CALL" if m["mercado"].endswith("COMPRA") else "PUT",
                  "strike": _dec(t["strike"]), "vencimento_mes": m["prazo"],
                  "day_trade": any(_OBS_DAY_TRADE.match(x) for x in t["resto"].split()[1:])}
        out.append(n)
    return out


def _valor(rotulo: str, leiaute: str) -> Decimal | None:
    m = re.search(rf"(?<!\w){re.escape(rotulo)}[ \t]+({_NUM})", leiaute)
    return _dec(m[1]) if m else None


def _ler_bovespa(corrido: str, leiaute: str) -> dict:
    """Ações e opções. Nas notas de várias páginas os totais vêm só na última."""
    liquido = _LIQUIDO.search(leiaute)
    negocios = ler_negocios(corrido)
    if not negocios or not liquido:
        raise NotaError("nota sem negócios ou sem os totais: confira se o PDF tem todas as páginas")
    total = _valor("Valor das operações", leiaute)
    soma = sum((n["valor"] for n in negocios), _ZERO)
    if total is None or soma != total:
        raise NotaError(f"a soma dos negócios lidos ({soma}) não bate com o valor das operações da nota ({total})")
    taxas = sum((_valor(t, leiaute) or _ZERO for t in _TAXAS), _ZERO)
    irrf_dt, irrf_op = (_dec(m[1]) if (m := r.search(leiaute)) else _ZERO for r in (_IRRF_DT, _IRRF_OP))
    return {"data_liquidacao": _data(liquido[1]), "valor_operacoes": total, "taxas": taxas, "irrf_day_trade": irrf_dt,
            "irrf_operacoes": irrf_op, "valor_liquido": _dec(liquido[2]) * (-1 if liquido[3] == "D" else 1),
            "bruto": sum((n["valor"] * (1 if n["cv"] == "V" else -1) for n in negocios), _ZERO), "negocios": negocios}


def _ler_futuros(corrido: str, leiaute: str) -> dict:
    """Nota da antiga BM&F (mini-índice, dólar...). O valor de cada negócio é o ajuste em reais, já com sinal."""
    negocios = []
    for linha in corrido.splitlines():
        if not _INICIO_FUTURO.match(linha):
            continue
        m = _NEGOCIO_FUTURO.match(linha)
        if not m:
            raise NotaError("há uma linha de futuros em formato não reconhecido: " + " ".join(linha.split()))
        negocios.append({
            "cv": m["cv"], "mercado": m["tipo"].strip(), "titulo": f"{m['mercadoria']} {m['venc']}",
            "papel": m["mercadoria"].replace(" ", ""), "vencimento": _data(m["venc"]), "quantidade": _dec(m["qtd"]),
            "preco": _dec(m["preco"]), "valor": _dec(m["valor"]) * (-1 if m["dc"] == "D" else 1),
            "classe": "futuro" if m["tipo"].strip() == "DAY TRADE" else None, "day_trade": True})

    def ultimo(titulo: str, pos: int) -> Decimal | None:
        """Número na posição ``pos`` da linha abaixo do título (última página que o tiver)."""
        achado = None
        linhas = [l for l in leiaute.splitlines() if l.strip()]
        for a, b in zip(linhas, linhas[1:]):
            if titulo in a and (vs := re.findall(rf"({_NUM})[ \t]*\|?[ \t]*([CD])?(?![\w,.])", b)):
                achado = _dec(vs[pos][0]) * (-1 if vs[pos][1] == "D" else 1)
        return achado

    total, custos = ultimo("Valor dos negócios", -1), ultimo("Total de custos operacionais", -1)
    irrf, liquido = ultimo("IRRF Day Trade (proj.)", 1), ultimo("Total líquido da nota", -1)
    if not negocios or None in (total, custos, irrf, liquido):
        raise NotaError("nota de futuros sem negócios ou sem os totais: confira se o PDF tem todas as páginas")
    soma = sum((n["valor"] for n in negocios), _ZERO)
    if soma != total:
        raise NotaError(f"a soma dos ajustes lidos ({soma}) não bate com o valor dos negócios da nota ({total})")
    return {"data_liquidacao": None, "valor_operacoes": abs(total), "taxas": abs(custos), "irrf_day_trade": abs(irrf),
            "irrf_operacoes": _ZERO, "valor_liquido": liquido, "bruto": total, "negocios": negocios}


def ler_notas(pdf: bytes, senha: str | None = None) -> list[dict]:
    """Todas as notas do arquivo, em ordem de pregão. Um PDF da Clear pode juntar notas de bolsa e de futuros."""
    paginas = _paginas(pdf, senha)
    if not any(p[0].strip() for p in paginas):
        raise NotaError("o PDF não tem texto (parece uma imagem escaneada): use o arquivo original da corretora")
    grupos: dict[tuple, list[tuple[str, str]]] = {}
    for corrido, leiaute in paginas:
        cab, cnpj = _CABECALHO.search(leiaute), _CNPJ.search(leiaute)
        if not cab or not cnpj:
            raise NotaError("não reconheci este PDF como nota de negociação da Clear")
        grupos.setdefault((cnpj[0], cab[1].replace(".", ""), _data(cab[2])), []).append((corrido, leiaute))
    notas = []
    for (cnpj, numero, pregao), pags in grupos.items():
        corrido, leiaute = ("\n".join(p[i] for p in pags) for i in (0, 1))
        futuros = "Vlr de Operação/Ajuste" in leiaute
        try:
            n = (_ler_futuros if futuros else _ler_bovespa)(corrido, leiaute)
        except NotaError as e:
            raise NotaError(f"nota {numero}: {e}") from e
        # o IRRF pode ou não ter sido descontado do líquido
        descontos = n["bruto"] - n["valor_liquido"] - n["taxas"]
        dt, op = n["irrf_day_trade"], n["irrf_operacoes"]
        avisos = [] if descontos in (_ZERO, dt, op, dt + op) else [
            f"os custos lidos não explicam o valor líquido da nota (diferença de R$ {descontos}): "
            "confira as taxas antes de gravar"]
        # comum (0,005%): só vale o que saiu do líquido, porque abaixo de R$ 1,00 no mês a corretora não retém.
        # day trade (1%): não tem essa dispensa, então vale o valor informado na nota
        n["irrf_retido"] = {"day": dt, "comum": op if descontos == dt + op or descontos == op != dt else _ZERO}
        corretora = _CORRETORA.search(leiaute)
        notas.append({"corretora": re.split(r"\s{2,}", corretora[1])[0] if corretora else None, "corretora_cnpj": cnpj,
                      "numero": numero, "data_pregao": pregao, "futuros": futuros, "avisos": avisos, **n})
    return sorted(notas, key=lambda n: n["data_pregao"])


def ratear(total: Decimal, pesos: list[Decimal]) -> list[Decimal]:
    """Divide ``total`` em centavos na proporção dos pesos; a soma das partes é exatamente ``total``."""
    soma = sum(pesos, _ZERO)
    if not soma:
        return [_ZERO for _ in pesos]
    exatos = [total * p / soma for p in pesos]
    partes = [e.quantize(_CENT, ROUND_DOWN) for e in exatos]
    falta = int((total - sum(partes, _ZERO)) / _CENT)
    for i in sorted(range(len(pesos)), key=lambda i: exatos[i] - partes[i], reverse=True)[:falta]:
        partes[i] += _CENT
    return partes


def agrupar(nota: dict) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Consolida os negócios por série, papel ou contrato. Retorna (operações, negócios não importáveis, FIIs, avisos).

    Compra e venda do mesmo papel no pregão formam day trade até a menor das quantidades; o que sobra é operação
    comum. Vários negócios do mesmo lado viram um só, pelo preço médio. As taxas da nota são rateadas entre
    todos os negócios, inclusive os que não serão importados: pelo valor ou, nos futuros, pela quantidade.
    """
    fora = [n for n in nota["negocios"] if n["classe"] is None]
    series: dict[str, list[dict]] = {}
    for n in nota["negocios"]:
        if n["classe"]:
            series.setdefault(n["papel"], []).append(n)
    ops, fiis, avisos = [], [], []

    def op(ns: list[dict], regime: str, cv: str, qtd: Decimal, preco: Decimal, saida: Decimal | None = None):
        n = ns[0]
        ops.append({**{k: n.get(k) for k in ("classe", "papel", "serie", "tipo", "strike", "vencimento_mes", "objeto")},
                    "regime": regime, "lado": "Venda" if cv == "V" else "Compra", "quantidade": qtd, "preco": preco,
                    "preco_saida": saida, "valor": qtd * (preco + (saida or _ZERO))})

    def totais(ns: list[dict], cv: str) -> tuple[Decimal, Decimal]:
        ls = [n for n in ns if n["cv"] == cv]
        q = sum((n["quantidade"] for n in ls), _ZERO)
        return q, (sum((n["quantidade"] * n["preco"] for n in ls), _ZERO) / q if q else _ZERO)

    def futuro(ns: list[dict]):
        (qc, pc), (qv, pv) = totais(ns, "C"), totais(ns, "V")
        if qc != qv:
            raise NotaError(f"{ns[0]['papel']}: day trade com compra ({qc}) e venda ({qv}) de quantidades diferentes")
        ops.append({"classe": "futuro", "papel": ns[0]["papel"], "vencimento": ns[0]["vencimento"], "regime": "Day trade",
                    "lado": "Venda" if ns[0]["cv"] == "V" else "Compra", "quantidade": qc, "preco_compra": round(pc, 4),
                    "preco_venda": round(pv, 4), "resultado": sum((n["valor"] for n in ns), _ZERO), "valor": qc + qv})

    for serie, ns in series.items():
        if ns[0]["classe"] == "futuro":
            futuro(ns)
            continue
        if ns[0]["classe"] == "fii":
            (qc, pc), (qv, pv) = totais(ns, "C"), totais(ns, "V")
            qdt = min(qc, qv)
            fiis.append({"papel": codigo_provavel(serie) or serie, "compra": qc, "venda": qv,
                         "valor": sum((n["valor"] for n in ns), _ZERO),
                         "lucro_dt": max((pv - pc) * qdt, _ZERO), "vendido": (qv - qdt) * pv})
            continue
        if ns[0]["classe"] == "rf":  # aporte e resgate são lançamentos separados, mesmo no mesmo dia
            for cv in ("C", "V"):
                q, p = totais(ns, cv)
                if q:
                    op(ns, "Comum", cv, q, p)
            continue
        if len({(n["classe"], n.get("tipo"), n.get("strike")) for n in ns}) > 1:
            raise NotaError(f"{serie} aparece na nota com tipos ou strikes diferentes")
        (qc, pc), (qv, pv) = totais(ns, "C"), totais(ns, "V")
        qdt = min(qc, qv)
        marcados = [n for n in ns if n["day_trade"]]
        if bool(marcados) != bool(qdt):
            avisos.append(f"{serie}: a marca de day trade da nota não combina com as quantidades compradas e vendidas; "
                          "confira o regime")
        resto = [(cv, q - qdt, p) for cv, q, p in (("C", qc, pc), ("V", qv, pv)) if q > qdt]
        if qdt:
            (mc, mpc), (mv, mpv) = totais(marcados, "C"), totais(marcados, "V")
            if resto and mc == mv == qdt:  # a nota diz quais negócios são o day trade
                pc, pv = mpc, mpv
                cv, q, _ = resto[0]
                resto = [(cv, q, totais([n for n in ns if not n["day_trade"]], cv)[1])]
            elif resto:
                avisos.append(f"{serie}: parte é day trade e parte é operação comum; usei o preço médio do dia nas duas")
            abre = ns[0]["cv"]  # a nota não traz horário; o lado inicial não muda o resultado
            op(ns, "Day trade", abre, qdt, pv if abre == "V" else pc, pc if abre == "V" else pv)
        for cv, q, p in resto:
            op(ns, "Comum", cv, q, p)
    partes = ratear(nota["taxas"], [o["valor"] for o in ops] + [n["quantidade" if nota["futuros"] else "valor"] for n in fora]
                   + [f["valor"] for f in fiis])
    for i, o in enumerate(ops):
        o["linha"], o["taxas"] = i + 1, partes[i]
    for f, t in zip(fiis, partes[len(ops) + len(fora):]):
        f["taxas"] = t
    _ratear_irrf(nota, ops, fora, fiis)
    return ops, fora, fiis, avisos


def _ratear_irrf(nota: dict, ops: list[dict], fora: list[dict], fiis: list[dict]) -> None:
    """Põe em cada operação a sua parte do IRRF retido: day trade pelo lucro, comum pelo valor vendido.

    A parte dos FIIs e do que fica fora da importação não vai para nenhuma operação. LFTS11 e LFTB11 têm retenção própria.
    """
    def lucro(o: dict) -> Decimal:
        if o["regime"] != "Day trade":
            return _ZERO
        dif = o["resultado"] if o["classe"] == "futuro" else (
            (o["preco"] - o["preco_saida"]) * o["quantidade"] * (1 if o["lado"] == "Venda" else -1))
        return max(dif - o["taxas"], _ZERO)

    def vendido(o: dict) -> Decimal:
        return o["valor"] if (o["regime"], o["lado"]) == ("Comum", "Venda") and o["classe"] != "rf" else _ZERO

    fora_v = sum((n["valor"] for n in fora if n["cv"] == "V" and not nota["futuros"]), _ZERO)
    for chave, pesos in (("day", [lucro(o) for o in ops] + [f["lucro_dt"] for f in fiis] + [_ZERO]),
                         ("comum", [vendido(o) for o in ops] + [f["vendido"] for f in fiis] + [fora_v])):
        for o, v in zip(ops, ratear(nota["irrf_retido"][chave], pesos)):
            o["irrf"] = o.get("irrf", _ZERO) + v
