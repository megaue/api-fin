"""Encerramento (total ou parcial) de lotes de cotacoes.operacao_opcao. Requer sql/006."""
import hashlib
import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, model_validator

from .analises import autenticar

router = APIRouter(prefix="/v1/opcoes", tags=["opcoes"], dependencies=[Depends(autenticar)])

_CENT = Decimal("0.01")


class EncerramentoIn(BaseModel):
    desfecho: Literal["Recompra", "Venda", "Vencimento", "Exercício"]
    data_desfecho: date
    quantidade: Decimal | None = Field(
        default=None, gt=0,
        description="Quantidade encerrada. Ausente (ou igual ao saldo) = encerramento total; menor que o saldo = parcial.")
    preco_encerramento_unitario: Decimal | None = Field(
        default=None, ge=0, description="Obrigatório em Recompra/Venda; proibido em Vencimento/Exercício.")
    taxas_totais: Decimal | None = Field(
        default=None, ge=0,
        description="Custos TOTAIS do lote (abertura + encerramento); 0 se confirmado sem taxa. Só no encerramento total. "
                    "Alternativa: taxas_encerramento.")
    taxas_encerramento: Decimal | None = Field(
        default=None, ge=0,
        description="Custos só do encerramento. Somados à abertura (taxas_abertura ou as já gravadas no lote). "
                    "Obrigatório no parcial.")
    taxas_abertura: Decimal | None = Field(
        default=None, ge=0,
        description="Custos de abertura do lote inteiro, a ratear entre as partes. Se ausente, usa as taxas já gravadas "
                    "no lote; se também não houver, é obrigatório (0 se confirmado sem taxa).")
    strike: Decimal | None = Field(default=None, ge=0, description="Strike efetivo. Obrigatório (e só vale) no Exercício.")
    custo_fiscal_acoes: Decimal | None = Field(
        default=None, ge=0,
        description="Custo fiscal total das ações vendidas no exercício (call vendida / put comprada), da parte encerrada.")

    @model_validator(mode="after")
    def _regras(self):
        if self.desfecho in ("Recompra", "Venda"):
            if self.preco_encerramento_unitario is None:
                raise ValueError("preco_encerramento_unitario é obrigatório em Recompra/Venda")
        elif self.preco_encerramento_unitario is not None:
            raise ValueError("preco_encerramento_unitario não se aplica a Vencimento/Exercício")
        if self.desfecho == "Exercício":
            if self.strike is None:
                raise ValueError("strike (efetivo) é obrigatório no Exercício")
        elif self.strike is not None or self.custo_fiscal_acoes is not None:
            raise ValueError("strike e custo_fiscal_acoes só valem no Exercício")
        if (self.taxas_totais is None) == (self.taxas_encerramento is None):
            raise ValueError("informe exatamente um entre taxas_totais e taxas_encerramento")
        if self.taxas_totais is not None and self.taxas_abertura is not None:
            raise ValueError("taxas_abertura só se usa junto com taxas_encerramento")
        return self


def _norm(v):
    return None if v is None else format(v.normalize(), "f") if v != 0 else "0"


def _hash(id_: int, r: EncerramentoIn) -> str:
    d = {k: (v.isoformat() if isinstance(v, date) else _norm(v) if isinstance(v, Decimal) else v)
         for k, v in r.model_dump().items()}
    d["id"] = id_
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


def _linha(cur, id_: int) -> dict:
    cur.execute("SELECT * FROM cotacoes.vw_operacao_opcao WHERE id = %s", (id_,))
    return cur.fetchone()


def _estrategias(cur, id_: int) -> list[dict]:
    cur.execute("SELECT e.id, e.nome, e.situacao FROM cotacoes.estrategia_opcao e "
                "WHERE e.id IN (SELECT estrategia_id FROM cotacoes.estrategia_opcao_perna WHERE operacao_opcao_id = %s) "
                "ORDER BY e.id", (id_,))
    return cur.fetchall()


def _resposta(cur, encerrada_id: int, origem_id: int, repetida: bool) -> dict:
    out = _linha(cur, encerrada_id)
    saldo = _linha(cur, origem_id) if origem_id != encerrada_id else None
    out["saldo_aberto"] = saldo if saldo and saldo["desfecho"] is None else None
    out["estrategias"] = _estrategias(cur, origem_id)
    out["repetida"] = repetida
    return out


def _atualiza_estrategias(cur, origem_id: int) -> None:
    """Encerra a estratégia só quando TODAS as pernas têm lote vinculado e esse lote já tem desfecho.
    Perna sem vínculo (não executada/não ligada) ou com lote em aberto (inclui saldo de parcial) mantém 'Em aberto'."""
    cur.execute(
        "UPDATE cotacoes.estrategia_opcao e SET situacao = 'Encerrada', atualizado_em = now() "
        "WHERE e.situacao <> 'Encerrada' "
        "  AND e.id IN (SELECT estrategia_id FROM cotacoes.estrategia_opcao_perna WHERE operacao_opcao_id = %s) "
        "  AND NOT EXISTS (SELECT 1 FROM cotacoes.estrategia_opcao_perna p "
        "                  LEFT JOIN cotacoes.operacao_opcao o ON o.id = p.operacao_opcao_id "
        "                  WHERE p.estrategia_id = e.id AND (o.id IS NULL OR o.desfecho IS NULL))", (origem_id,))


def _rateio(total: Decimal, parte: Decimal, todo: Decimal) -> tuple[Decimal, Decimal]:
    """Divide `total` proporcionalmente à quantidade; a soma das partes é exatamente `total`."""
    fechada = (total * parte / todo).quantize(_CENT, ROUND_HALF_UP)
    return fechada, total - fechada


def encerrar(conn, id_: int, req: EncerramentoIn, chave: str) -> dict:
    """Roda numa única transação (commit/rollback é de quem chama). Levanta HTTPException em erro de negócio."""
    h = _hash(id_, req)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.operacao_opcao WHERE id = %s FOR UPDATE", (id_,))
        lote = cur.fetchone()
        if lote is None:
            raise HTTPException(404, "lote não encontrado")
        # advisory lock do grupo (mesma chave natural sem quantidade): serializa a atribuição de `sequencia`
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                    ("|".join(str(lote[k]) for k in ("lado", "data_abertura", "serie", "tipo", "regime")),))

        cur.execute("SELECT * FROM cotacoes.operacao_opcao_encerramento WHERE idempotency_key = %s", (chave,))
        previo = cur.fetchone()
        if previo:
            if previo["hash_conteudo"] != h:
                raise HTTPException(409, "Idempotency-Key já utilizada com conteúdo diferente")
            return _resposta(cur, previo["operacao_encerrada_id"], previo["operacao_origem_id"], True)

        if lote["desfecho"] is not None:
            raise HTTPException(409, f"lote já encerrado ({lote['desfecho']} em {lote['data_desfecho']})")
        if req.desfecho == "Recompra" and lote["lado"] != "Venda":
            raise HTTPException(422, "'Recompra' só vale para lote de lado 'Venda'")
        if req.desfecho == "Venda" and lote["lado"] != "Compra":
            raise HTTPException(422, "'Venda' só vale para lote de lado 'Compra'")
        if req.data_desfecho < lote["data_abertura"]:
            raise HTTPException(422, "data_desfecho deve ser >= data_abertura")

        saldo = lote["quantidade"]
        qtd = req.quantidade if req.quantidade is not None else saldo
        if qtd > saldo:
            raise HTTPException(422, f"quantidade ({qtd}) excede o saldo aberto do lote ({saldo})")
        parcial = qtd < saldo

        vende_acoes = req.desfecho == "Exercício" and (lote["tipo"], lote["lado"]) in (("CALL", "Venda"), ("PUT", "Compra"))
        if req.custo_fiscal_acoes is not None and not vende_acoes:
            raise HTTPException(422, "custo_fiscal_acoes só se aplica quando há venda de ações no exercício "
                                     "(CALL vendida ou PUT comprada)")
        if vende_acoes and req.custo_fiscal_acoes is None:
            raise HTTPException(422, "custo_fiscal_acoes é obrigatório: o exercício implica venda das ações")

        # --- custos ---
        if req.taxas_totais is not None:
            if parcial:
                raise HTTPException(422, "no encerramento parcial use taxas_encerramento (+ taxas_abertura); "
                                         "taxas_totais só vale no encerramento total")
            taxas_fechada, taxas_saldo = req.taxas_totais, None
        else:
            abertura = req.taxas_abertura if req.taxas_abertura is not None else lote["taxas_totais"]
            if abertura is None:
                raise HTTPException(422, "taxas de abertura desconhecidas: informe taxas_abertura "
                                         "(0 se confirmado que não houve taxa)")
            if parcial:
                ab_fechada, ab_saldo = _rateio(abertura, qtd, saldo)
                taxas_fechada, taxas_saldo = ab_fechada + req.taxas_encerramento, ab_saldo
            else:
                taxas_fechada, taxas_saldo = abertura + req.taxas_encerramento, None

        campos = {"desfecho": req.desfecho, "data_desfecho": req.data_desfecho,
                  "preco_encerramento_unitario": req.preco_encerramento_unitario,
                  "taxas_totais": taxas_fechada,
                  "strike": req.strike if req.desfecho == "Exercício" else lote["strike"],
                  "custo_fiscal_acoes": req.custo_fiscal_acoes}
        try:
            if not parcial:
                cur.execute(
                    "UPDATE cotacoes.operacao_opcao SET desfecho=%(desfecho)s, data_desfecho=%(data_desfecho)s, "
                    "preco_encerramento_unitario=%(preco_encerramento_unitario)s, taxas_totais=%(taxas_totais)s, "
                    "strike=%(strike)s, custo_fiscal_acoes=%(custo_fiscal_acoes)s, atualizado_em=now() "
                    "WHERE id=%(id)s", {**campos, "id": id_})
                encerrada = id_
            else:
                cur.execute(
                    "SELECT coalesce(max(sequencia),0)+1 AS s FROM cotacoes.operacao_opcao "
                    "WHERE lado=%s AND data_abertura=%s AND serie=%s AND tipo=%s AND regime=%s",
                    [lote[k] for k in ("lado", "data_abertura", "serie", "tipo", "regime")])
                seq = cur.fetchone()["s"]
                cur.execute(
                    "INSERT INTO cotacoes.operacao_opcao (lado, data_abertura, data_desfecho, serie, tipo, regime, "
                    "desfecho, quantidade, premio_unitario, preco_encerramento_unitario, strike, taxas_totais, "
                    "custo_fiscal_acoes, sequencia, lote_origem_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    [lote["lado"], lote["data_abertura"], campos["data_desfecho"], lote["serie"], lote["tipo"],
                     lote["regime"], campos["desfecho"], qtd, lote["premio_unitario"],
                     campos["preco_encerramento_unitario"], campos["strike"], campos["taxas_totais"],
                     campos["custo_fiscal_acoes"], seq, id_])
                encerrada = cur.fetchone()["id"]
                cur.execute("UPDATE cotacoes.operacao_opcao SET quantidade=%s, taxas_totais=%s, atualizado_em=now() "
                            "WHERE id=%s", (saldo - qtd, taxas_saldo, id_))
            cur.execute("INSERT INTO cotacoes.operacao_opcao_encerramento "
                        "(idempotency_key, hash_conteudo, operacao_origem_id, operacao_encerrada_id, parcial) "
                        "VALUES (%s,%s,%s,%s,%s)", (chave, h, id_, encerrada, parcial))
        except pgerr.UniqueViolation as e:
            raise HTTPException(409, f"conflito de unicidade ({e.diag.constraint_name}); repita a solicitação")
        if not parcial:
            _atualiza_estrategias(cur, id_)
        return _resposta(cur, encerrada, id_, False)


@router.post(
    "/operacoes/{operacao_id}/encerramento",
    responses={404: {"description": "Lote inexistente"},
               409: {"description": "Lote já encerrado, ou Idempotency-Key já usada com conteúdo diferente"},
               422: {"description": "Dados inválidos (volume acima do saldo, taxas/strike/custo fiscal ausentes...)"}},
    summary="Registra o encerramento (total ou parcial) de um lote já executado na corretora")
def encerrar_lote(
    operacao_id: int, req: EncerramentoIn, request: Request,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
):
    """Devolve a linha de `vw_operacao_opcao` do lote encerrado (no parcial, é o NOVO lote encerrado) mais
    `saldo_aberto` (linha do lote que continua aberto, ou null), `estrategias` e `repetida` (true = reenvio da
    mesma solicitação; nada foi gravado de novo)."""
    with request.app.state.write_pool.connection() as conn:
        with conn.transaction():
            return encerrar(conn, operacao_id, req, idempotency_key)
