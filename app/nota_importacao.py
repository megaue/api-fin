"""Importação da nota de negociação: prévia (cruza com o que já está lançado) e gravação. Requer sql/014, 015 e 016.

O usuário confirma, linha a linha, se a opção é abertura ou fechamento e qual é o código da ação. O PDF
pode ter várias notas. A gravação refaz a leitura e roda numa única transação: ou grava tudo o que foi confirmado, ou
nada. O que ficou como ignorar pode ser importado depois, lendo o mesmo PDF; o que já entrou não entra de novo.
"""
import base64
import binascii
import logging
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, SecretStr, field_validator

from .encerramento import EncerramentoIn, encerrar
from .nota_corretagem import (SUFIXOS, NotaError, agrupar, codigo_provavel, ler_notas, ratear, titulo_acao,
                               vencimento_provavel)
from .opcoes import OperacaoOpcaoIn, inserir_operacao

log = logging.getLogger("uvicorn.error")
_ZERO = Decimal(0)
MAX_PDF = 5 * 1024 * 1024
SEM_TABELA = "banco desatualizado: aplicar sql/014, sql/015 e sql/016 (importação de notas)"
_COD = r"^[A-Za-z0-9]+$"


class NotaIn(BaseModel):
    pdf_base64: str = Field(min_length=1, max_length=MAX_PDF * 4 // 3 + 4)
    senha: SecretStr | None = Field(default=None, max_length=200)  # só abre o PDF; não é gravada nem registrada


class Parte(BaseModel):
    lote_id: int | None = None  # None = abre posição nova
    quantidade: Decimal = Field(gt=0)


class Decisao(BaseModel):
    linha: str = Field(max_length=60)  # "número da nota:linha", como veio na prévia
    acao: Literal["abertura", "fechamento", "lancar", "ignorar"]  # "lancar" = ação, futuro ou renda fixa
    partes: list[Parte] = Field(default=[], max_length=100)
    ativo: str | None = Field(default=None, pattern=_COD, max_length=20)         # código da ação
    ativo_objeto: str | None = Field(default=None, pattern=_COD, max_length=20)  # opção que abre posição
    vencimento: date | None = None                                               # série ainda sem cadastro
    titulo_id: int | None = None                                                 # renda fixa; None = título novo
    ganho: Decimal = Field(default=_ZERO, ge=0)                                  # resgate de renda fixa
    ir_iof: Decimal = Field(default=_ZERO, ge=0)

    _up = field_validator("ativo", "ativo_objeto", mode="before")(lambda v: (v.strip().upper() or None)
                                                                  if isinstance(v, str) else v)


class ImportarIn(NotaIn):
    decisoes: list[Decisao] = Field(min_length=1, max_length=500)


def _ler(req: NotaIn) -> list[dict]:
    """Notas do PDF, cada uma com suas operações ("ops"), FIIs e negócios fora da importação."""
    try:
        pdf = base64.b64decode(req.pdf_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "arquivo inválido")
    try:
        notas = ler_notas(pdf, req.senha.get_secret_value() if req.senha else None)
        for n in notas:
            n["ops"], n["fora"], n["fiis"], avisos = agrupar(n)
            n["avisos"] = n["avisos"] + avisos
            for o in n["ops"]:
                o["id"] = f"{n['numero']}:{o['linha']}"
                o["chave"] = f"{o['papel']}|{o['regime']}|{o['lado']}"
    except NotaError as e:
        raise HTTPException(422, str(e))
    return notas


def _registro(cur, nota: dict, travar: bool = False) -> dict:
    """O que já entrou desta nota. Itens cujos lançamentos foram todos apagados ou cancelados não contam mais."""
    try:
        cur.execute("SELECT id, criado_em, itens FROM cotacoes.nota_corretagem "
                    "WHERE corretora_cnpj = %s AND numero = %s AND data_pregao = %s" + (" FOR UPDATE" if travar else ""),
                    (nota["corretora_cnpj"], nota["numero"], nota["data_pregao"]))
        reg = cur.fetchone() or {"id": None, "criado_em": None, "itens": []}
        reg["itens"] = _ativos(cur, reg["itens"])
    except pgerr.UndefinedTable:
        raise HTTPException(500, SEM_TABELA)  # 503 faria a tela pedir o token de novo
    for o in nota["ops"]:
        # itens gravados antes de existir a chave são reconhecidos pelo número da linha
        o["importada"] = any(i["chave"] == o["chave"] if "chave" in i else i["linha"] == o["linha"] for i in reg["itens"])
    return reg


def _ativos(cur, itens: list[dict]) -> list[dict]:
    """Itens que ainda têm algum lançamento (nem todos apagados ou cancelados)."""
    ids = {c: [x for i in itens for x in _ids(i, c)] for c in ("operacao", "acao", "futuro", "rf")}
    cur.execute("SELECT 'operacao' AS c, id FROM cotacoes.operacao_opcao WHERE id = ANY(%s) UNION ALL "
                "SELECT 'acao', id FROM cotacoes.acao_lancamento WHERE id = ANY(%s) AND cancelado_em IS NULL UNION ALL "
                "SELECT 'futuro', id FROM cotacoes.futuro_operacao WHERE id = ANY(%s) AND cancelado_em IS NULL UNION ALL "
                "SELECT 'rf', id FROM cotacoes.rf_lancamento WHERE id = ANY(%s) AND cancelado_em IS NULL",
                (ids["operacao"], ids["acao"], ids["futuro"], ids["rf"]))
    vivos = {(r["c"], r["id"]) for r in cur.fetchall()}
    return [i for i in itens if any((c, x) in vivos for c in ids for x in _ids(i, c))]


def irrf_retido(conn) -> list[dict]:
    """IRRF das notas importadas, por operação ainda lançada: data, numero, papel, regime e valor."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT numero, data_pregao, itens FROM cotacoes.nota_corretagem ORDER BY data_pregao, id")
        itens = [{**i, "data": n["data_pregao"], "numero": n["numero"]} for n in cur.fetchall() for i in n["itens"]
                 if Decimal(i.get("irrf") or 0)]
        itens = _ativos(cur, itens) if itens else []
    return [{"data": i["data"], "numero": i["numero"], "papel": i.get("ativo") or i.get("papel") or i.get("serie"),
             "valor": Decimal(i["irrf"]), "regime": "Day trade" if i["acao"] == "day_trade" else "Comum"} for i in itens]


def _ids(item: dict, classe: str) -> list[int]:
    return item.get(f"{classe}_ids") or ([item["operacao_id"]] if classe == "operacao" and "operacao_id" in item else [])


SQL_LOTES = """
SELECT o.id, o.quantidade, o.premio_unitario, o.data_abertura, o.taxas_totais, g.nome AS estrategia
FROM cotacoes.operacao_opcao o LEFT JOIN cotacoes.estrategia_opcao g ON g.id = o.estrategia_id
WHERE o.serie = %s AND o.tipo = %s AND o.lado = %s AND o.desfecho IS NULL AND o.data_abertura <= %s
ORDER BY o.data_abertura, o.id
"""
# o que já está lançado no pregão da nota para a mesma série: entrada do mesmo lado ou saída do lado oposto
SQL_REPETIDOS = """
SELECT id, lado, regime, quantidade, desfecho, data_abertura = %(dia)s AS entrada FROM cotacoes.operacao_opcao
WHERE serie = %(serie)s AND (
    (%(day)s AND regime = 'Day trade' AND data_abertura = %(dia)s)
 OR (NOT %(day)s AND regime = 'Comum' AND data_abertura = %(dia)s AND lado = %(lado)s AND lote_origem_id IS NULL)
 OR (NOT %(day)s AND regime = 'Comum' AND data_desfecho = %(dia)s AND lado = %(oposto)s
     AND desfecho IN ('Recompra', 'Venda')))
ORDER BY id
"""


SQL_ACOES_REPETIDAS = """
SELECT id, tipo, regime, quantidade, preco FROM cotacoes.acao_lancamento
WHERE ativo = %s AND data = %s AND cancelado_em IS NULL AND NOT exercicio_opcao AND tipo = ANY(%s) AND regime = %s
ORDER BY id
"""


def sugerir_codigo(papel: str, lembrados: dict[str, str], ativos: list[dict]) -> str | None:
    """Código da ação a partir do nome na nota: o já usado em outra nota, o nome do cadastro ou um palpite que
    exista no cadastro. Sem certeza, None (o usuário preenche)."""
    if papel in lembrados:
        return lembrados[papel]
    iguais = [a["codigo"] for a in ativos if a["nome"] and titulo_acao(a["nome"].upper())[0] == papel]
    if len(iguais) == 1:
        return iguais[0]
    palpite = codigo_provavel(papel)
    return palpite if palpite and (palpite[:4] in papel.split() and palpite.endswith("11") or palpite in papel.split()
                                or palpite in {a["codigo"] for a in ativos}) else None


def alocar(quantidade: Decimal, lotes: list[dict]) -> list[dict]:
    """Consome os lotes na ordem recebida; o que passar do saldo deles abre posição nova (lote_id None)."""
    partes, falta = [], quantidade
    for l in lotes:
        if falta <= 0:
            break
        q = min(falta, l["quantidade"])
        partes.append({"lote_id": l["id"], "quantidade": q})
        falta -= q
    if falta > 0:
        partes.append({"lote_id": None, "quantidade": falta})
    return partes


def _oposto(lado: str) -> str:
    return "Compra" if lado == "Venda" else "Venda"


def previa(conn, req: NotaIn) -> dict:
    notas = _ler(req)
    with conn.cursor(row_factory=dict_row) as cur:
        for n in notas:
            n["registro"] = _registro(cur, n)
        cur.execute("SELECT codigo, nome FROM cotacoes.ativo WHERE strike IS NULL")
        ativos = cur.fetchall()
        cur.execute("SELECT i->>'papel' AS papel, i->>'ativo' AS ativo FROM cotacoes.nota_corretagem n, "
                    "jsonb_array_elements(n.itens) i WHERE i->>'ativo' IS NOT NULL ORDER BY n.id")
        lembrados = {r["papel"]: r["ativo"] for r in cur.fetchall()}
        usado: dict[int, Decimal] = {}     # saldo de lote já sugerido para outra linha do mesmo arquivo
        abre: dict[tuple, str] = {}        # (série, lado) -> nota do arquivo que abre a posição
        for n in notas:
            for o in n["ops"]:
                o["ja_lancadas"], o["avisos"] = [], []
                if o["importada"]:
                    o["sugestao"] = "ignorar"
                elif o["classe"] == "acao":
                    _previa_acao(cur, n, o, lembrados, ativos)
                elif o["classe"] == "futuro":
                    _previa_futuro(cur, n, o)
                elif o["classe"] == "rf":
                    _previa_rf(cur, n, o)
                else:
                    _previa_opcao(cur, n, o, usado, abre)
    return {"notas": [{"nota": {k: n[k] for k in ("corretora", "numero", "data_pregao", "data_liquidacao", "valor_liquido",
                                                  "taxas", "irrf_day_trade", "irrf_operacoes", "futuros", "avisos")},
                       "operacoes": n["ops"], "fiis": n["fiis"],
                       "nao_importaveis": [{k: f[k] for k in ("cv", "mercado", "titulo", "quantidade", "preco")}
                                           for f in n["fora"]],
                       "importada_em": n["registro"]["criado_em"] if n["registro"]["itens"] else None} for n in notas]}


def _previa_opcao(cur, nota: dict, o: dict, usado: dict[int, Decimal], abre: dict[tuple, str]) -> None:
    day, oposto = o["regime"] == "Day trade", _oposto(o["lado"])
    cur.execute(SQL_REPETIDOS, {"serie": o["serie"], "dia": nota["data_pregao"], "day": day, "lado": o["lado"],
                                "oposto": oposto})
    o["ja_lancadas"] = cur.fetchall()
    lotes = []
    if not day:
        cur.execute(SQL_LOTES, (o["serie"], o["tipo"], oposto, nota["data_pregao"]))
        lotes = [{**l, "quantidade": l["quantidade"] - usado.get(l["id"], _ZERO)} for l in cur.fetchall()]
        lotes = [l for l in lotes if l["quantidade"] > 0]
    o["lotes"] = lotes
    # escolhas de fechamento: cada lote sozinho e, havendo mais de um, todos do mais antigo ao mais novo
    conjuntos = ([lotes] if len(lotes) > 1 else []) + [[l] for l in lotes]
    o["fechamentos"] = [{"lotes": [l["id"] for l in ls], "partes": alocar(o["quantidade"], ls)} for ls in conjuntos]
    o["sugestao"] = "ignorar" if o["ja_lancadas"] else "fechamento" if lotes else "abertura"
    o["avisos"] = [f"lote #{l['id']} sem taxas de abertura"
                   for l in lotes if l["taxas_totais"] is None]
    if o["sugestao"] == "fechamento":
        for p in o["fechamentos"][0]["partes"]:
            if p["lote_id"] is not None:
                usado[p["lote_id"]] = usado.get(p["lote_id"], _ZERO) + p["quantidade"]
    elif o["sugestao"] == "abertura" and not day:
        if (o["serie"], oposto) in abre:
            o["sugestao"] = "ignorar"
            o["avisos"].append(f"fecha a nota {abre[o['serie'], oposto]}: grave a abertura e leia o PDF de novo")
        else:
            abre[o["serie"], o["lado"]] = nota["numero"]
    cur.execute("SELECT strike, vencimento FROM cotacoes.ativo WHERE codigo = %s", (o["serie"],))
    cad = cur.fetchone()
    o["ativo_objeto"] = o["objeto"] or _objeto_anterior(cur, o["serie"])
    o["vencimento"] = cad["vencimento"] if cad else None
    o["vencimento_sugerido"] = None if o["vencimento"] else vencimento_provavel(o["serie"], o["vencimento_mes"])
    if cad is None and not day:
        o["avisos"].append("série nova: confira o vencimento")
    elif cad and cad["strike"] is not None and cad["strike"] != o["strike"]:
        o["avisos"].append(f"strike no cadastro: {cad['strike']}")


def _previa_futuro(cur, nota: dict, o: dict) -> None:
    cur.execute("SELECT id, quantidade FROM cotacoes.futuro_operacao WHERE data = %s AND contrato = %s "
                "AND cancelado_em IS NULL ORDER BY id", (nota["data_pregao"], o["papel"]))
    o["ja_lancadas"] = cur.fetchall()
    o["sugestao"] = "ignorar" if o["ja_lancadas"] else "lancar"


def _previa_rf(cur, nota: dict, o: dict) -> None:
    """Compra = aporte pelo custo (com taxas); venda = resgate do valor recebido (sem taxas)."""
    cur.execute("SELECT id, nome FROM cotacoes.rf_titulo WHERE ativo ORDER BY nome")
    o["titulos"] = cur.fetchall()
    # o usuário pode ter cadastrado o título como 'LFTS11', 'Investo LFTS'...
    o["titulo_id"] = next((t["id"] for t in o["titulos"] if o["papel"][:4] in t["nome"].upper()), None)
    o["valor_lancado"] = _valor_rf(o)
    cur.execute("SELECT id, tipo, valor_bruto FROM cotacoes.rf_lancamento WHERE titulo_id = %s AND data = %s AND tipo = %s "
                "AND cancelado_em IS NULL ORDER BY id", (o["titulo_id"], nota["data_pregao"], _tipo_rf(o)))
    o["ja_lancadas"] = cur.fetchall()
    o["sugestao"] = "ignorar" if o["ja_lancadas"] else "lancar"
    if o["lado"] == "Venda":
        o["avisos"].append("ganho e IR não vêm na nota")


def _tipo_rf(o: dict) -> str:
    return "aporte" if o["lado"] == "Compra" else "resgate"


def _valor_rf(o: dict) -> Decimal:
    return round(o["valor"] + (o["taxas"] if o["lado"] == "Compra" else -o["taxas"]), 2)


def _previa_acao(cur, nota: dict, o: dict, lembrados: dict, ativos: list[dict]) -> None:
    o["ativo"] = sugerir_codigo(o["papel"], lembrados, ativos)
    outro = o["papel"].split()[-1] not in SUFIXOS
    if outro:
        o["avisos"].append("pode ser ETF, com IR diferente do de ações")
    if o["ativo"]:
        tipos = ["compra", "venda"] if o["regime"] == "Day trade" else [o["lado"].lower()]
        cur.execute(SQL_ACOES_REPETIDAS, (o["ativo"], nota["data_pregao"], tipos, o["regime"]))
        o["ja_lancadas"] = cur.fetchall()
    else:
        o["avisos"].append("preencha o código")
    o["sugestao"] = "ignorar" if o["ja_lancadas"] or outro else "lancar"


def _objeto_anterior(cur, serie: str) -> str | None:
    """Ativo-objeto do último lançamento com a mesma raiz ou, na falta, o padrão da raiz."""
    cur.execute("SELECT ativo_objeto FROM cotacoes.operacao_opcao WHERE left(serie, 4) = %s AND ativo_objeto IS NOT NULL "
                "ORDER BY id DESC LIMIT 1", (serie[:4],))
    r = cur.fetchone()
    if r is None:
        cur.execute("SELECT ativo_objeto FROM cotacoes.raiz_ativo WHERE raiz = %s", (serie[:4],))
        r = cur.fetchone()
    return r["ativo_objeto"] if r else None


def _conferir_decisoes(notas: list[dict], decisoes: list[Decisao]) -> dict[str, Decisao]:
    por = {d.linha: d for d in decisoes}
    linhas = [(n, o) for n in notas for o in n["ops"]]
    if any(o["importada"] and o["id"] in por for _, o in linhas):
        raise HTTPException(409, "parte deste PDF já foi importada: leia o arquivo de novo")
    linhas = [(n, o) for n, o in linhas if not o["importada"]]
    if len(por) != len(decisoes) or set(por) != {o["id"] for _, o in linhas}:
        raise HTTPException(422, "as confirmações não correspondem às linhas do PDF: leia o arquivo de novo")
    for nota, o in linhas:
        d = por[o["id"]]
        if d.acao != "ignorar" and (d.acao == "lancar") != (o["classe"] != "opcao"):
            raise HTTPException(422, f"{o['papel']}: escolha inválida para este tipo de papel")
        if d.acao == "lancar" and o["classe"] == "acao" and not d.ativo:
            raise HTTPException(422, f"{o['papel']}: informe o código da ação")
        if (d.ganho or d.ir_iof) and (o["classe"], o["lado"]) != ("rf", "Venda"):
            raise HTTPException(422, f"{o['papel']}: ganho e IR só entram no resgate de renda fixa")
        if d.ir_iof > d.ganho or (o["classe"] == "rf" and d.ganho > _valor_rf(o)):
            raise HTTPException(422, f"{o['papel']}: confira o ganho e o IR (o IR não passa do ganho, nem o ganho do resgate)")
        if d.vencimento and d.vencimento < nota["data_pregao"]:
            raise HTTPException(422, f"{o['papel']}: o vencimento é anterior ao pregão da nota")
        lotes = [p.lote_id for p in d.partes if p.lote_id is not None]
        if d.acao != "fechamento":
            if d.partes:
                raise HTTPException(422, f"{o['serie']}: só fechamento indica lotes")
            continue
        if o["regime"] == "Day trade":
            raise HTTPException(422, f"{o['serie']}: day trade já entra aberto e encerrado")
        if (not lotes or len(set(lotes)) != len(lotes) or len(d.partes) - len(lotes) > 1
                or sum((p.quantidade for p in d.partes), _ZERO) != o["quantidade"]):
            raise HTTPException(422, f"{o['serie']}: a divisão entre os lotes não soma a quantidade da nota")
    if all(d.acao == "ignorar" for d in decisoes):
        raise HTTPException(422, "nenhuma operação para gravar: todas estão como ignorar")
    return por


def _abrir(cur, nota: dict, o: dict, d: Decisao, quantidade: Decimal, taxas: Decimal) -> int:
    from .posicoes import _garantir_ativo_objeto  # posicoes importa este módulo
    day = o["regime"] == "Day trade"
    if d.ativo_objeto:
        _garantir_ativo_objeto(cur, d.ativo_objeto)
    if d.vencimento and not day:  # completa o cadastro da série sem alterar o que já existe
        cur.execute("INSERT INTO cotacoes.ativo AS a (codigo, vencimento, strike) VALUES (%s, %s, %s) "
                    "ON CONFLICT (codigo) DO UPDATE SET vencimento = coalesce(a.vencimento, EXCLUDED.vencimento), "
                    "strike = coalesce(a.strike, EXCLUDED.strike) WHERE a.vencimento IS NULL",
                    (o["serie"], d.vencimento, o["strike"]))
    op = OperacaoOpcaoIn(
        lado=o["lado"], data_abertura=nota["data_pregao"], serie=o["serie"], tipo=o["tipo"], regime=o["regime"],
        quantidade=quantidade, premio_unitario=o["preco"], strike=o["strike"], taxas_totais=taxas,
        ativo_objeto=d.ativo_objeto,
        data_desfecho=nota["data_pregao"] if day else None, preco_encerramento_unitario=o["preco_saida"],
        desfecho=("Recompra" if o["lado"] == "Venda" else "Venda") if day else None)
    try:
        return inserir_operacao(cur, op)
    except pgerr.UniqueViolation:
        raise HTTPException(409, f"{o['serie']}: já existe um lançamento igual (mesmo dia, lado e quantidade); "
                                 "nada foi gravado")


def _lancar_acao(cur, nota: dict, o: dict, ativo: str) -> list[int]:
    """Ação à vista: uma linha, ou duas (compra e venda) no day trade."""
    from .posicoes import AcaoIn, inserir_acao  # posicoes importa este módulo
    oposto = _oposto(o["lado"])
    pontas = [(o["lado"], o["preco"])] + ([(oposto, o["preco_saida"])] if o["regime"] == "Day trade" else [])
    ids = []
    for (lado, preco), taxas in zip(pontas, ratear(o["taxas"], [p for _, p in pontas])):
        a = AcaoIn(data=nota["data_pregao"], ativo=ativo, tipo=lado.lower(), quantidade=o["quantidade"], preco=preco,
                   taxas=taxas, regime=o["regime"], observacao=f"nota {nota['numero']}")
        cur.execute("SELECT 1 FROM cotacoes.acao_lancamento WHERE data = %s AND ativo = %s AND tipo = %s AND regime = %s "
                    "AND quantidade = %s AND preco = %s AND cancelado_em IS NULL",
                    (a.data, a.ativo, a.tipo, a.regime, a.quantidade, a.preco))
        if cur.fetchone():
            raise HTTPException(409, f"{ativo}: já existe um lançamento igual (mesmo dia, operação, quantidade e preço); "
                                     "nada foi gravado")
        try:
            ids.append(inserir_acao(cur, a)["id"])
        except HTTPException as e:
            raise HTTPException(e.status_code, f"{ativo}: {e.detail}; nada foi gravado")
    return ids


def _fechar(conn, cur, nota: dict, o: dict, lote_id: int, quantidade: Decimal, taxas: Decimal) -> int:
    cur.execute("SELECT serie, tipo, lado, quantidade, taxas_totais FROM cotacoes.operacao_opcao WHERE id = %s FOR UPDATE",
                (lote_id,))
    lote = cur.fetchone()
    if lote is None or (lote["serie"], lote["tipo"], lote["lado"]) != (o["serie"], o["tipo"], _oposto(o["lado"])):
        raise HTTPException(422, f"{o['serie']}: o lote #{lote_id} não corresponde a esta operação")
    enc = EncerramentoIn(
        desfecho="Recompra" if lote["lado"] == "Venda" else "Venda", data_desfecho=nota["data_pregao"],
        quantidade=quantidade, preco_encerramento_unitario=o["preco"], taxas_encerramento=taxas,
        taxas_abertura=_ZERO if lote["taxas_totais"] is None else None)
    chave = f"nota:{nota['corretora_cnpj']}:{nota['numero']}:{nota['data_pregao']}:{o['linha']}:{lote_id}"
    try:
        return encerrar(conn, lote_id, enc, chave)["id"]
    except HTTPException as e:
        raise HTTPException(e.status_code, f"{o['serie']}, lote #{lote_id}: {e.detail}; nada foi gravado")


def _lancar_rf(cur, nota: dict, o: dict, d: Decisao) -> tuple[str, list[int]]:
    """Aporte ou resgate no título escolhido (ou em um novo, com o código do papel). Retorna o nome do título e os ids."""
    from .posicoes import RfIn, inserir_rf  # posicoes importa este módulo
    if d.titulo_id is None:
        cur.execute("INSERT INTO cotacoes.rf_titulo (nome, tipo, indexador) VALUES (%s, 'ETF', 'Selic') "
                    "ON CONFLICT (nome) DO UPDATE SET nome = EXCLUDED.nome RETURNING id, nome", (o["papel"],))
    else:
        cur.execute("SELECT id, nome FROM cotacoes.rf_titulo WHERE id = %s", (d.titulo_id,))
    titulo = cur.fetchone()
    if titulo is None:
        raise HTTPException(422, f"{o['papel']}: título de renda fixa inexistente; nada foi gravado")
    lancs = [("ganho", d.ganho, d.ir_iof)] if d.ganho else []
    lancs.append((_tipo_rf(o), _valor_rf(o), _ZERO))
    ids = []
    for tipo, valor, ir_iof in lancs:
        cur.execute("SELECT 1 FROM cotacoes.rf_lancamento WHERE titulo_id = %s AND data = %s AND tipo = %s "
                    "AND valor_bruto = %s AND cancelado_em IS NULL", (titulo["id"], nota["data_pregao"], tipo, valor))
        if cur.fetchone():
            raise HTTPException(409, f"{titulo['nome']}: já existe um lançamento igual (mesmo dia, operação e valor); "
                                     "nada foi gravado")
        try:
            ids.append(inserir_rf(cur, RfIn(titulo_id=titulo["id"], data=nota["data_pregao"], tipo=tipo, valor_bruto=valor,
                                            ir_iof=ir_iof, observacao=f"nota {nota['numero']}: {o['quantidade']} cotas"))["id"])
        except HTTPException as e:
            raise HTTPException(e.status_code, f"{titulo['nome']}: {e.detail}; nada foi gravado")
    return titulo["nome"], ids


def _lancar_futuro(cur, nota: dict, o: dict) -> int:
    cur.execute("SELECT 1 FROM cotacoes.futuro_operacao WHERE data = %s AND contrato = %s AND quantidade = %s "
                "AND resultado_bruto = %s AND cancelado_em IS NULL",
                (nota["data_pregao"], o["papel"], o["quantidade"], o["resultado"]))
    if cur.fetchone():
        raise HTTPException(409, f"{o['papel']}: já existe um lançamento igual (mesmo dia, quantidade e resultado); "
                                 "nada foi gravado")
    cur.execute("INSERT INTO cotacoes.futuro_operacao (data, contrato, vencimento, quantidade, preco_compra, preco_venda, "
                "resultado_bruto, taxas, observacao) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (nota["data_pregao"], o["papel"], o["vencimento"], o["quantidade"], o["preco_compra"], o["preco_venda"],
                 o["resultado"], o["taxas"], f"nota {nota['numero']}"))
    return cur.fetchone()["id"]


def historico(conn, limite: int, mes: str | None = None) -> dict:
    """Notas importadas (do mês "AAAA-MM" ou todas), da mais nova para a mais antiga, com a situação atual de cada
    lançamento que saiu delas, e os meses que têm nota."""
    with conn.cursor(row_factory=dict_row) as cur:
        try:
            cur.execute("SELECT id, corretora, numero, data_pregao, valor_liquido, taxas, criado_em, itens "
                        "FROM cotacoes.nota_corretagem WHERE %(mes)s::text IS NULL OR to_char(data_pregao, 'YYYY-MM') = %(mes)s "
                        "ORDER BY data_pregao DESC, id DESC LIMIT %(limite)s", {"mes": mes, "limite": limite})
            notas = cur.fetchall()
            cur.execute("SELECT to_char(data_pregao, 'YYYY-MM') AS mes, count(*) AS notas FROM cotacoes.nota_corretagem "
                        "GROUP BY 1 ORDER BY 1 DESC")
            meses = cur.fetchall()
            lancs = {}
            for classe, sql in SQL_HISTORICO.items():
                ids = [x for n in notas for i in n["itens"] for x in _ids(i, classe)]
                if ids:
                    cur.execute(sql, (ids,))
                    lancs |= {(classe, r["id"]): r for r in cur.fetchall()}
        except (pgerr.UndefinedTable, pgerr.UndefinedColumn):
            raise HTTPException(500, SEM_TABELA)
    for n in notas:
        n["itens"] = [_detalhe(i, lancs) for i in n["itens"]]
    return {"itens": notas, "meses": meses}


SQL_HISTORICO = {
    "operacao": "SELECT id, tipo, strike, premio_unitario, preco_encerramento_unitario, desfecho, resultado_tributavel, lado "
                "FROM cotacoes.vw_operacao_opcao WHERE id = ANY(%s)",
    "acao": "SELECT id, tipo, quantidade, preco, taxas, cancelado_em FROM cotacoes.acao_lancamento WHERE id = ANY(%s)",
    "futuro": "SELECT id, preco_compra, preco_venda, resultado_bruto - taxas AS resultado, cancelado_em "
              "FROM cotacoes.futuro_operacao WHERE id = ANY(%s)",
    "rf": "SELECT id, tipo, valor_bruto, cancelado_em FROM cotacoes.rf_lancamento WHERE id = ANY(%s)",
}


def _detalhe(item: dict, lancs: dict) -> dict:
    """Item do histórico. ``preco`` e ``preco_saida`` são compra e venda no day trade; ``valor`` só na renda fixa."""
    classe = next((c for c in SQL_HISTORICO if _ids(item, c)), None)
    ls = [lancs[classe, x] for x in _ids(item, classe) if (classe, x) in lancs] if classe else []
    d = {"papel": item.get("ativo") or item.get("titulo") or item.get("papel") or item.get("serie"), "classe": classe,
         "acao": item["acao"], "quantidade": item["quantidade"], "lote_id": item.get("lote_id"), "lado": None, "tipo": None,
         "strike": None, "preco": None, "preco_saida": None, "valor": None, "resultado": None,
         "situacao": "excluído" if not ls else "cancelado" if all(l.get("cancelado_em") for l in ls) else None}
    if not ls:
        return d
    l, day = ls[0], item["acao"] == "day_trade"
    if classe == "operacao":
        precos = l["premio_unitario"], l["preco_encerramento_unitario"]
        # quem fecha opera no lado oposto ao do lote
        lado = l["lado"] if item["acao"] != "fechamento" else _oposto(l["lado"])
        d |= {"lado": None if day else lado, "tipo": l["tipo"], "strike": l["strike"]}
        if day:
            d["preco"], d["preco_saida"] = precos if l["lado"] == "Compra" else precos[::-1]
        else:
            d["preco"] = precos[item["acao"] == "fechamento"]
        if item["acao"] != "abertura":
            d["resultado"] = l["resultado_tributavel"]
        elif l["desfecho"]:
            d["situacao"] = "encerrada depois"
    elif classe == "acao":
        por = {x["tipo"]: x for x in ls}
        if day and len(por) == 2:
            c, v = por["compra"], por["venda"]
            d |= {"preco": c["preco"], "preco_saida": v["preco"],
                  "resultado": round((v["preco"] - c["preco"]) * c["quantidade"] - c["taxas"] - v["taxas"], 2)}
        else:
            d["preco"] = l["preco"]
    elif classe == "futuro":
        d |= {"preco": l["preco_compra"], "preco_saida": l["preco_venda"], "resultado": l["resultado"]}
    else:
        d["valor"] = next((x["valor_bruto"] for x in ls if x["tipo"] == item["acao"]), None)
    return d


def importar(conn, req: ImportarIn) -> dict:
    """Roda numa única transação (commit/rollback é de quem chama)."""
    notas = _ler(req)
    with conn.cursor(row_factory=dict_row) as cur:
        # uma importação por vez: duas simultâneas do mesmo PDF não podem gravar em dobro
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('nota_corretagem'))")
        for n in notas:
            n["registro"] = _registro(cur, n, travar=True)
        por = _conferir_decisoes(notas, req.decisoes)
        gravadas = []
        for n in notas:
            itens = _gravar_nota(conn, cur, n, por)
            if itens:
                gravadas.append({"numero": n["numero"], "data_pregao": n["data_pregao"], "itens": itens})
    log.info("notas_importadas notas=%d itens=%d", len(gravadas), sum(len(g["itens"]) for g in gravadas))
    return {"notas": gravadas}


def _gravar_nota(conn, cur, nota: dict, por: dict[str, Decisao]) -> list[dict]:
    novos = []

    def item(o: dict, acao: str, quantidade: Decimal, irrf: Decimal | None = None, **extra):
        novos.append({"linha": o["linha"], "chave": o["chave"], "papel": o["papel"], "acao": acao,
                      "quantidade": str(quantidade), "irrf": str(o["irrf"] if irrf is None else irrf), **extra})

    # compras antes das vendas, para a posição da ação não ficar negativa no meio da gravação
    for o in sorted(nota["ops"], key=lambda o: o["lado"] != "Compra"):
        d = por.get(o["id"])
        if d is None or d.acao == "ignorar":
            continue
        day = o["regime"] == "Day trade"
        if o["classe"] == "futuro":
            item(o, "day_trade", o["quantidade"], futuro_ids=[_lancar_futuro(cur, nota, o)])
            continue
        if o["classe"] == "rf":
            titulo, ids = _lancar_rf(cur, nota, o, d)
            item(o, _tipo_rf(o), o["quantidade"], titulo=titulo, rf_ids=ids)
            continue
        if o["classe"] == "acao":
            item(o, "day_trade" if day else o["lado"].lower(), o["quantidade"], ativo=d.ativo,
                 acao_ids=_lancar_acao(cur, nota, o, d.ativo))
            continue
        partes = d.partes if d.acao == "fechamento" else [Parte(quantidade=o["quantidade"])]
        qtds = [p.quantidade for p in partes]
        for p, tx, irrf in zip(partes, ratear(o["taxas"], qtds), ratear(o["irrf"], qtds)):
            id_ = (_abrir(cur, nota, o, d, p.quantidade, tx) if p.lote_id is None
                   else _fechar(conn, cur, nota, o, p.lote_id, p.quantidade, tx))
            item(o, "day_trade" if day else "abertura" if p.lote_id is None else "fechamento", p.quantidade,
                 irrf, operacao_ids=[id_], lote_id=p.lote_id)
    if not novos:
        return []
    reg = nota["registro"]
    itens = sorted(reg["itens"] + novos, key=lambda i: i["linha"])
    dados = {"operacao_ids": [x for i in itens for x in _ids(i, "operacao")],
             "acao_ids": [x for i in itens for x in _ids(i, "acao")], "itens": Jsonb(itens)}
    if reg["id"] is None:
        dados |= {k: nota[k] for k in ("corretora_cnpj", "corretora", "numero", "data_pregao", "data_liquidacao",
                                       "valor_liquido", "taxas", "irrf_day_trade", "irrf_operacoes")}
        cur.execute(f"INSERT INTO cotacoes.nota_corretagem ({', '.join(dados)}) "
                    f"VALUES ({', '.join(['%s'] * len(dados))})", list(dados.values()))
    else:
        cur.execute("UPDATE cotacoes.nota_corretagem SET operacao_ids = %s, acao_ids = %s, itens = %s WHERE id = %s",
                    [*dados.values(), reg["id"]])
    return sorted(novos, key=lambda i: i["linha"])
