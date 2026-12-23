"""Motor de margem estimada (B3) — método experimental ``proxy_hp2``.

Fase 1: funções puras, sem banco nem rotas.

* R = Σ |q| × (−campo) das opções avulsas (compra: MTM[2]; venda: MTM[3], base 0
  após o split por ';'), horizonte holdingDay 2.
* G = Σ q_aceita × crédito_unitário das garantias (phi1 == phi2).
* L = 0 (liquidez não modelada).
* Sem compensação de travas/spreads: pernas que pertencem a uma estratégia
  (``estrategia_id``) ficam FORA de R e são listadas em ``excluidas_estrategia``.
"""
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Optional

METODO = "proxy_hp2"
HOLDING_DAY = 2
TOL_ABS = Decimal("0.10")
TOL_REL = Decimal("0.0001")  # 0,01 %
_Q4 = Decimal("0.0001")
_Q2 = Decimal("0.01")


class MargemError(ValueError):
    pass


def _check(ok: bool, msg: str) -> None:
    if not ok:
        raise MargemError(msg)


def _dec(v: str) -> Decimal:
    try:
        return Decimal(v.replace(",", "."))
    except Exception as e:  # InvalidOperation
        raise MargemError(f"decimal inválido: {v!r}") from e


@dataclass(frozen=True)
class Instrumento:
    id: str
    origem: str
    preco: Decimal
    codigo: str
    # campos do MTM do holdingDay 2: compra_phi1, venda_phi1, cred_phi1, cred_phi2 (None = vazio)
    compra: Optional[Decimal]
    venda: Optional[Decimal]
    cred_phi1: Optional[Decimal]
    cred_phi2: Optional[Decimal]


@dataclass(frozen=True)
class Posicao:
    codigo: str                      # código B3 (já resolvido pela equivalência)
    quantidade: int                  # >0 comprado, <0 vendido (garantia: >0)
    tipo: str                        # "opcao" | "garantia"
    estrategia_id: Optional[int] = None


def _opt(v: str) -> Optional[Decimal]:
    return _dec(v) if v != "" else None


_CAMPOS_MTM = ("compra", "venda", "cred_phi1", "cred_phi2")


def _juntar(a: Instrumento, b: Instrumento) -> Optional[Instrumento]:
    """Une duas linhas do mesmo código que se completam; None se algum campo preenchido divergir.

    id, origem e preço vêm da linha que tem compra/venda (se nenhuma tiver, de ``a``).
    """
    campos = {}
    for c in _CAMPOS_MTM:
        x, y = getattr(a, c), getattr(b, c)
        if x is not None and y is not None and x != y:
            return None
        campos[c] = y if x is None else x
    base = b if a.compra is None and a.venda is None and (b.compra is not None or b.venda is not None) else a
    return replace(base, **campos)


def parse_mt(lines: Iterable[str], codigos: Optional[set] = None,
             data_base: Optional[str] = None,
             ambiguos: Optional[set] = None,
             juntados: Optional[set] = None) -> tuple[dict, int, int]:
    """Lê o MaximumTheoreticalMargin.csv. Retorna (instrumentos, n_instr, n_mtm).

    Valida cabeçalho, instrumento/MTM duplicado ou órfão e registro inesperado.
    Só guarda os ``codigos`` pedidos (todos, se None) e só o holdingDay 2.
    Código repetido é erro, salvo se ``ambiguos`` (set) for passado (importação em massa): linhas que se
    completam (ex.: uma só com compra/venda, outra só com crédito) viram um único instrumento, e o código
    entra em ``juntados`` (set, opcional); com algum campo divergente, o código sai de ``hits`` e entra em
    ``ambiguos`` (``calcular`` rejeitará o código).
    """
    it = iter(lines)
    cab = next(it, "").split(";")
    _check(len(cab) == 3 and cab[1] == "maximumTheoreticalMargin" and cab[2] == "1", "cabeçalho inválido")
    _check(data_base is None or cab[0] == data_base, f"data-base {cab[0]} != {data_base}")
    vistos, atual, dias = set(), None, set()
    hits: dict[str, Instrumento] = {}
    n_mtm = 0
    for i, line in enumerate(it, 2):
        if not line:
            continue
        row = line.split(";")
        if row[0] == "INSTRUMENT":
            _check(len(row) == 6 and row[3] == "BVMF", f"instrumento inválido linha {i}")
            chave = (row[2], row[1])
            _check(chave not in vistos, "instrumento duplicado")
            vistos.add(chave)
            atual, dias = row, set()
        elif row[0] == "MTM":
            _check(atual is not None, "MTM órfão")
            _check(len(row) == 7 and not row[-1], f"MTM inválido linha {i}")
            dia = int(row[1])
            _check(dia not in dias, "MTM duplicado")
            dias.add(dia)
            for c in row[2:6]:
                if c:
                    _dec(c)
            n_mtm += 1
            if dia == HOLDING_DAY and (codigos is None or atual[5] in codigos):
                cod = atual[5]
                if ambiguos is not None and cod in ambiguos:
                    continue
                _check(ambiguos is not None or cod not in hits, f"código ambíguo: {cod}")
                novo = Instrumento(atual[1], atual[2], _dec(atual[4]), cod, *(_opt(c) for c in row[2:6]))
                if cod not in hits:
                    hits[cod] = novo
                    continue
                junto = _juntar(hits[cod], novo)
                if junto is None:
                    ambiguos.add(cod)
                    del hits[cod]
                else:
                    hits[cod] = junto
                if juntados is not None:
                    (juntados.discard if junto is None else juntados.add)(cod)
        else:
            raise MargemError(f"registro inesperado linha {i}")
    if codigos is not None:
        faltam = codigos - set(hits)
        _check(not faltam, f"instrumento ausente: {sorted(faltam)}")
    return hits, len(vistos), n_mtm


def _q4(x: Decimal) -> str:
    return str(x.quantize(_Q4, ROUND_HALF_UP))


def calcular(posicoes: Iterable[Posicao], mt: dict, limites: dict,
             liquidez: Decimal = Decimal(0), ignorar_ausentes: bool = False) -> dict:
    """Calcula R, G, L, S, aporte, excedente e uso_pct (decimais como string).

    ``ignorar_ausentes``: série/ativo que não está no MT (ex.: MT desatualizado) fica fora do cálculo e é
    listado em ``ausentes_mt``, em vez de interromper.
    """
    R = G = Decimal(0)
    opcoes, garantias, excluidas, ausentes = [], [], [], []
    for p in posicoes:
        _check(p.tipo in ("opcao", "garantia"), f"tipo inválido: {p.tipo}")
        _check(p.quantidade != 0, f"quantidade zero: {p.codigo}")
        if p.tipo == "opcao" and p.estrategia_id is not None:
            excluidas.append({"codigo": p.codigo, "quantidade": p.quantidade,
                              "estrategia_id": p.estrategia_id,
                              "motivo": "sem_compensacao_de_travas"})
            continue
        ins = mt.get(p.codigo)
        if ins is None and ignorar_ausentes:
            ausentes.append({"codigo": p.codigo, "quantidade": p.quantidade, "tipo": p.tipo})
            continue
        _check(ins is not None, f"série ausente no MT: {p.codigo}")
        if p.tipo == "opcao":
            campo = ins.compra if p.quantidade > 0 else ins.venda
            _check(campo is not None, f"campo MTM vazio (nulo ≠ zero): {p.codigo}")
            risco = -campo * abs(p.quantidade)
            _check(risco >= 0, f"sinal inesperado: {p.codigo}")
            R += risco
            opcoes.append({"codigo": p.codigo, "quantidade": p.quantidade, "risco": _q4(risco)})
        else:
            _check(p.quantidade > 0, f"garantia com quantidade ≤ 0: {p.codigo}")
            _check(p.codigo in limites, f"limite ausente: {p.codigo}")
            _check(ins.cred_phi1 is not None and ins.cred_phi1 == ins.cred_phi2,
                   f"crédito phi1 ≠ phi2 ou vazio: {p.codigo}")
            qa = min(p.quantidade, int(limites[p.codigo]))
            val = ins.cred_phi1 * qa
            G += val
            garantias.append({"codigo": p.codigo, "quantidade": p.quantidade,
                              "quantidade_aceita": qa, "credito": _q4(val)})
    L = Decimal(liquidez)
    S = G + L - R
    M = max(Decimal(0), R - L)
    return {
        "metodo": METODO,
        "compensacao_travas": False,
        "liquidez_modelada": False,
        "R": _q4(R), "G": _q4(G), "L": _q4(L), "S": _q4(S),
        "aporte": _q4(max(Decimal(0), -S)),
        "excedente": _q4(max(Decimal(0), S)),
        "uso_pct": str((100 * M / G).quantize(_Q2, ROUND_HALF_UP)) if G > 0 else None,
        "opcoes": opcoes, "garantias": garantias,
        "excluidas_estrategia": excluidas,
        "ausentes_mt": ausentes,
    }


def dentro_tolerancia(calculado: Decimal, informado: Decimal, base: Decimal) -> bool:
    """|calculado − informado| ≤ max(R$ 0,10; 0,01 % de ``base``)."""
    return abs(calculado - informado) <= max(TOL_ABS, abs(base) * TOL_REL)
