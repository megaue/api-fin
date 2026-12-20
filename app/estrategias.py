"""Montagem manual de estratégias: tipos, conferência das pernas e resumo (ganho/risco/equilíbrio).

Funções puras (sem banco). A rota de criação (opcoes.criar_estrategia) chama `conferir` antes de gravar quando
`tipo_estrategia` é informado; sem tipo, o comportamento antigo continua (sem conferência estrutural).

Convenções:
- Travas a crédito e iron condor: ganho máximo = crédito líquido; risco = largura × qtd − crédito (igual à view antiga).
- Travas a débito: ganho máximo = largura × qtd − débito; risco = débito. A sql/013 aplica o mesmo na view.
- Equilíbrio: lado PUT vai em `equilibrio_inferior`, lado CALL em `equilibrio_superior`.
- Série B3: 5ª letra A–L = CALL (jan–dez), M–X = PUT (jan–dez).
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

TIPOS_ESTRATEGIA = {
    "trava_alta_credito": "Trava de alta (crédito)",
    "trava_alta_debito": "Trava de alta (débito)",
    "trava_baixa_credito": "Trava de baixa (crédito)",
    "trava_baixa_debito": "Trava de baixa (débito)",
    "iron_condor": "Iron condor",
    "personalizada": "Personalizada",
}
DEBITO = {"trava_alta_debito", "trava_baixa_debito"}

# modelo de cada tipo: (lado, tipo) por perna, do menor para o maior strike; o painel usa a mesma ordem
MODELOS = {
    "trava_alta_credito": [("Compra", "PUT"), ("Venda", "PUT")],     # put spread vendida (bull put)
    "trava_alta_debito": [("Compra", "CALL"), ("Venda", "CALL")],    # call spread comprada (bull call)
    "trava_baixa_credito": [("Venda", "CALL"), ("Compra", "CALL")],  # call spread vendida (bear call)
    "trava_baixa_debito": [("Venda", "PUT"), ("Compra", "PUT")],     # put spread comprada (bear put)
    "iron_condor": [("Compra", "PUT"), ("Venda", "PUT"), ("Venda", "CALL"), ("Compra", "CALL")],
}
_MESES = "jan fev mar abr mai jun jul ago set out nov dez".split()


@dataclass
class Perna:
    lado: str
    tipo: str
    serie: str
    strike: Decimal
    quantidade: Decimal
    premio_unitario: Decimal


def _p(x) -> Perna:
    g = x.get if isinstance(x, dict) else lambda k: getattr(x, k)
    return Perna(g("lado"), str(g("tipo")).upper(), str(g("serie")).upper(), Decimal(str(g("strike"))),
                 Decimal(str(g("quantidade"))), Decimal(str(g("premio_unitario"))))


def decodificar_serie(serie: str) -> tuple[str, int] | None:
    """(tipo, mês) pela 5ª letra da série B3; None se fora do padrão (ex.: 'PETRA300' -> ('CALL', 1))."""
    s = serie.upper()
    if len(s) < 6 or not s[:4].isalpha() or not ("A" <= s[4] <= "X") or not s[5].isdigit():
        return None
    i = ord(s[4]) - ord("A")
    return ("CALL" if i < 12 else "PUT"), i % 12 + 1


def _r(v: Decimal | None, casas="0.01") -> Decimal | None:
    return None if v is None else v.quantize(Decimal(casas))


def resumir(tipo: str | None, pernas: list) -> dict:
    """Crédito/débito, ganho máximo, risco máximo e equilíbrios, pelas mesmas regras da vw_estrategia_opcao (sql/013)."""
    ps = [_p(x) for x in pernas]
    q = min(p.quantidade for p in ps)
    credito = sum(((1 if p.lado == "Venda" else -1) * p.quantidade * p.premio_unitario for p in ps), Decimal(0))
    larg = Decimal(0)
    for t in ("PUT", "CALL"):
        ks = [p.strike for p in ps if p.tipo == t]
        if ks:
            larg = max(larg, max(ks) - min(ks))

    def k(lado, t, f):
        ks = [p.strike for p in ps if p.lado == lado and p.tipo == t]
        return f(ks) if ks else None

    put_v, call_v = k("Venda", "PUT", max), k("Venda", "CALL", min)
    put_c, call_c = k("Compra", "PUT", max), k("Compra", "CALL", min)
    unit = credito / q
    if tipo in DEBITO:
        ganho, risco = larg * q + credito, -credito
        inf = put_c + unit if tipo == "trava_baixa_debito" and put_c is not None else None
        sup = call_c - unit if tipo == "trava_alta_debito" and call_c is not None else None
    else:
        ganho, risco = credito, larg * q - credito
        inf = put_v - unit if put_v is not None else None
        sup = call_v + unit if call_v is not None else None
    return {"fluxo": "crédito" if credito > 0 else "débito" if credito < 0 else "zero",
            "credito_total": _r(credito), "credito_unitario": _r(unit, "0.0001"), "qtd_por_ponta": q,
            "largura": larg, "ganho_maximo": _r(ganho), "risco_maximo": _r(risco),
            "equilibrio_inferior": _r(inf), "equilibrio_superior": _r(sup),
            "indicativo": tipo not in MODELOS}


def conferir(tipo: str, pernas: list, vencimento: date, ativo_objeto: str | None = None,
             cadastro: dict[str, dict] | None = None) -> dict:
    """Confere se as pernas formam o tipo de estratégia escolhido.

    `cadastro` = {serie: {"vencimento": date|None, "strike": Decimal|None}} vindo de cotacoes.ativo (opcional).
    Retorna {"valida", "erros", "avisos", "resumo"}; `valida` = sem erros. Avisos não impedem gravar."""
    if tipo not in TIPOS_ESTRATEGIA:
        return {"valida": False, "erros": [f"tipo de estratégia desconhecido: {tipo}"], "avisos": [], "resumo": None}
    ps = [_p(x) for x in pernas]
    consultou, cadastro = cadastro is not None, cadastro or {}
    erros: list[str] = []
    avisos: list[str] = []
    estrito = tipo in MODELOS
    rot = TIPOS_ESTRATEGIA[tipo]

    # --- por perna: série x tipo/mês, cadastro, prêmio ---
    for n, p in enumerate(ps, 1):
        nome = f"perna {n} ({p.lado} {p.tipo} {p.serie})"
        dec = decodificar_serie(p.serie)
        if dec is None:
            avisos.append(f"{nome}: série fora do padrão B3; tipo e mês do vencimento não conferidos pela série")
        else:
            t, mes = dec
            if t != p.tipo:
                erros.append(f"{nome}: a série {p.serie} é de {t}, não de {p.tipo}")
            if mes != vencimento.month:
                msg = (f"{nome}: a série {p.serie} vence em {_MESES[mes - 1]}, mas o vencimento da estratégia é "
                       f"{vencimento:%d/%m/%Y}")
                (erros if estrito else avisos).append(msg)
        c = cadastro.get(p.serie)
        if c is None:
            if consultou:
                avisos.append(f"{nome}: série não cadastrada em ativos; strike e vencimento não conferidos com o cadastro")
        else:
            if c.get("strike") is not None and Decimal(str(c["strike"])) != p.strike:
                erros.append(f"{nome}: strike informado {p.strike:f}, cadastro da série diz {Decimal(str(c['strike'])):f}")
            if c.get("vencimento") is not None and c["vencimento"] != vencimento:
                msg = (f"{nome}: a série vence em {c['vencimento']:%d/%m/%Y} pelo cadastro, "
                       f"mas o vencimento da estratégia é {vencimento:%d/%m/%Y}")
                (erros if estrito else avisos).append(msg)
        if p.premio_unitario == 0:
            avisos.append(f"{nome}: prêmio zero")

    chaves = [(p.lado, p.tipo, p.serie) for p in ps]
    if len(chaves) != len(set(chaves)):
        erros.append("perna repetida (mesmo lado, tipo e série)")
    raizes = {p.serie[:4] for p in ps}
    if len(raizes) > 1:
        (erros if estrito else avisos).append(f"pernas de ativos diferentes: {', '.join(sorted(raizes))}")
    elif ativo_objeto and raizes and ativo_objeto.upper()[:4] not in raizes:
        avisos.append(f"as séries ({raizes.pop()}) não parecem ser de {ativo_objeto.upper()}")

    # --- estrutura do tipo escolhido ---
    if estrito:
        modelo = MODELOS[tipo]
        if len(ps) != len(modelo):
            erros.append(f"{rot} tem {len(modelo)} pernas; foram informadas {len(ps)}")
        else:
            esperado = sorted(modelo)
            obtido = sorted((p.lado, p.tipo) for p in ps)
            if obtido != esperado:
                fmt = lambda xs: ", ".join(f"{l} {t}" for l, t in xs)
                erros.append(f"{rot} precisa de {fmt(modelo)}; foram informadas {fmt(obtido)}")
            else:
                erros += _ordem_strikes(tipo, ps)
            if len({p.quantidade for p in ps}) > 1:
                erros.append(f"{rot}: todas as pernas devem ter a mesma quantidade "
                             f"(informado: {', '.join(f'{p.quantidade:f}' for p in ps)})")

    resumo = resumir(tipo, ps) if ps else None
    if estrito and resumo and not erros:
        cred = resumo["credito_total"]
        if tipo in DEBITO and cred >= 0:
            erros.append(f"{rot}: o resultado na entrada deveria ser débito (pagar), mas dá "
                         f"{'crédito' if cred > 0 else 'zero'} de R$ {abs(cred):f}. Confira os prêmios ou escolha a versão a crédito")
        elif tipo not in DEBITO and cred <= 0:
            erros.append(f"{rot}: o resultado na entrada deveria ser crédito (receber), mas dá "
                         f"{'débito' if cred < 0 else 'zero'} de R$ {abs(cred):f}. Confira os prêmios ou escolha a versão a débito")
        if not erros and resumo["risco_maximo"] < 0:
            erros.append("prêmio líquido maior que a largura entre strikes: confira os prêmios")
    if not estrito:
        avisos.append("Personalizada: ganho e risco máximos são indicativos (mesma fórmula das estratégias antigas)")
    return {"valida": not erros, "erros": erros, "avisos": avisos, "resumo": resumo}


def _ordem_strikes(tipo: str, ps: list[Perna]) -> list[str]:
    def s(lado, t):
        return next(p.strike for p in ps if p.lado == lado and p.tipo == t)

    rot = TIPOS_ESTRATEGIA[tipo]
    if tipo == "trava_alta_credito" and not s("Venda", "PUT") > s("Compra", "PUT"):
        return [f"{rot}: o strike da PUT vendida deve ser MAIOR que o da PUT comprada"]
    if tipo == "trava_alta_debito" and not s("Compra", "CALL") < s("Venda", "CALL"):
        return [f"{rot}: o strike da CALL comprada deve ser MENOR que o da CALL vendida"]
    if tipo == "trava_baixa_credito" and not s("Venda", "CALL") < s("Compra", "CALL"):
        return [f"{rot}: o strike da CALL vendida deve ser MENOR que o da CALL comprada"]
    if tipo == "trava_baixa_debito" and not s("Compra", "PUT") > s("Venda", "PUT"):
        return [f"{rot}: o strike da PUT comprada deve ser MAIOR que o da PUT vendida"]
    if tipo == "iron_condor":
        k1, k2, k3, k4 = s("Compra", "PUT"), s("Venda", "PUT"), s("Venda", "CALL"), s("Compra", "CALL")
        if not k1 < k2 < k3 < k4:
            return [f"{rot}: os strikes devem crescer assim: PUT comprada ({k1:f}) < PUT vendida ({k2:f}) "
                    f"< CALL vendida ({k3:f}) < CALL comprada ({k4:f})"]
    return []
