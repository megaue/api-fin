import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator, model_validator

from .config import settings
from .notificacao import notificar_analise

router = APIRouter(prefix="/v1/monitoramento-opcoes", tags=["monitoramento-opcoes"])
_bearer = HTTPBearer(auto_error=False)
TOLERANCIA = Decimal("0.005")


def autenticar(cred: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]):
    if cred is None or not hmac.compare_digest(cred.credentials.encode(), settings.api_token.encode()):
        raise HTTPException(401, "token inválido ou ausente", headers={"WWW-Authenticate": "Bearer"})


# ---------- entrada ----------
class _Fuso(BaseModel):
    @staticmethod
    def exige_fuso(v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("informe o fuso horário, ex.: 2026-12-02T17:10:00-03:00")
        return v


class PeriodoAnalise(_Fuso):
    inicio: datetime
    fim: datetime

    _fuso = field_validator("inicio", "fim")(_Fuso.exige_fuso)

    @model_validator(mode="after")
    def _ordem(self):
        if self.fim < self.inicio:
            raise ValueError("'fim' deve ser >= 'inicio'")
        return self


class Ponta(_Fuso):
    codigo: str = Field(pattern=r"^[A-Za-z0-9]+$")
    lado_saida: Literal["compra", "venda"]
    quantidade: Decimal = Field(gt=0)
    preco_saida_unitario: Decimal | None = Field(default=None, ge=0)
    fonte_preco_saida: str | None = Field(default=None, min_length=1, max_length=50)
    preco_saida_em: datetime | None = None

    _fuso = field_validator("preco_saida_em")(_Fuso.exige_fuso)

    @field_validator("codigo")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()


class Operacao(BaseModel):
    id_operacao: str = Field(min_length=1, max_length=200)
    status: Literal["estimativa", "dados_insuficientes"]
    fluxo_montagem: Decimal
    fluxo_saida_estimado: Decimal | None = None
    resultado_bruto_estimado: Decimal | None = None
    pontas: list[Ponta] = Field(min_length=1)

    @model_validator(mode="after")
    def _regras(self):
        if self.status == "dados_insuficientes":
            if self.fluxo_saida_estimado is not None or self.resultado_bruto_estimado is not None:
                raise ValueError(
                    "com status 'dados_insuficientes', fluxo_saida_estimado e "
                    "resultado_bruto_estimado devem ser null"
                )
            return self
        if self.fluxo_saida_estimado is None or self.resultado_bruto_estimado is None:
            raise ValueError("com status 'estimativa', fluxo de saída e resultado são obrigatórios")
        for p in self.pontas:
            if p.preco_saida_unitario is None or p.fonte_preco_saida is None or p.preco_saida_em is None:
                raise ValueError(
                    f"com status 'estimativa', a ponta {p.codigo} precisa de preco_saida_unitario, "
                    "fonte_preco_saida e preco_saida_em (senão use 'dados_insuficientes')"
                )
        soma = self.fluxo_montagem + self.fluxo_saida_estimado
        if abs(soma - self.resultado_bruto_estimado) > TOLERANCIA:
            raise ValueError(
                f"resultado_bruto_estimado ({self.resultado_bruto_estimado}) deve ser "
                f"fluxo_montagem + fluxo_saida_estimado ({soma})"
            )
        return self


class AnaliseRequest(BaseModel):
    periodo: PeriodoAnalise
    moeda: str = Field(pattern=r"^[A-Za-z]{3}$")
    operacoes: list[Operacao] = Field(min_length=1)
    comentario_analise: str | None = Field(default=None, max_length=20000)

    @field_validator("comentario_analise")
    @classmethod
    def _comentario(cls, v):
        v = (v or "").strip()
        return v or None

    @field_validator("moeda")
    @classmethod
    def _moeda(cls, v: str) -> str:
        return v.upper()

    @model_validator(mode="after")
    def _ids_unicos(self):
        ids = [o.id_operacao for o in self.operacoes]
        if len(ids) != len(set(ids)):
            raise ValueError("id_operacao duplicado no mesmo envio")
        return self


class AnaliseResponse(BaseModel):
    id_analise: uuid.UUID
    criado_em: datetime
    duplicada: bool = False


# ---------- idempotência ----------
def _canonico(v):
    if isinstance(v, BaseModel):
        return _canonico(v.model_dump())
    if isinstance(v, dict):
        return {k: _canonico(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_canonico(x) for x in v]
    if isinstance(v, Decimal):
        return format(v.normalize(), "f")  # 180.00 == 180.0
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat()  # mesmo instante, mesmo hash
    return v


def hash_conteudo(req: AnaliseRequest) -> str:
    raw = json.dumps(_canonico(req), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def hash_dados(req: AnaliseRequest) -> str:
    """Hash só do que define 'análise nova': operações, quantidades, preços de saída e
    horários dos preços. Ignora periodo, moeda, comentario_analise, fonte e Idempotency-Key."""
    ops = []
    for op in sorted(req.operacoes, key=lambda o: o.id_operacao):
        pontas = sorted(op.pontas, key=lambda p: (p.codigo, p.lado_saida))
        ops.append({
            "id": op.id_operacao, "status": op.status, "montagem": op.fluxo_montagem,
            "pontas": [{"c": p.codigo, "l": p.lado_saida, "q": p.quantidade,
                        "p": p.preco_saida_unitario, "em": p.preco_saida_em} for p in pontas],
        })
    raw = json.dumps(_canonico(ops), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------- persistência ----------
def gravar(conn, chave: str, req: AnaliseRequest) -> tuple[str, uuid.UUID, datetime, str]:
    """Retorna (estado, id_analise, criado_em, hash_conteudo_existente);
    estado: 'criada' | 'replay' (mesma chave) | 'duplicada' (dados iguais aos da última análise)."""
    h = hash_conteudo(req)
    hd = hash_dados(req)
    novo_id = uuid.uuid4()
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('cotacoes.analise'))")
        cur.execute(
            "SELECT id_analise, criado_em, hash_conteudo FROM cotacoes.analise WHERE idempotency_key = %s",
            (chave,),
        )
        row = cur.fetchone()
        if row:
            return "replay", row[0], row[1], row[2]
        cur.execute(
            "SELECT id_analise, criado_em, hash_dados, hash_conteudo FROM cotacoes.analise "
            "ORDER BY criado_em DESC LIMIT 1"
        )
        ultima = cur.fetchone()
        if ultima and ultima[2] == hd:
            return "duplicada", ultima[0], ultima[1], ultima[3]
        cur.execute(
            """INSERT INTO cotacoes.analise
                   (id_analise, idempotency_key, hash_conteudo, hash_dados, periodo_inicio, periodo_fim,
                    moeda, comentario_analise)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING criado_em""",
            (novo_id, chave, h, hd, req.periodo.inicio, req.periodo.fim, req.moeda,
             req.comentario_analise),
        )
        row = cur.fetchone()

        for op in req.operacoes:
            cur.execute(
                """INSERT INTO cotacoes.analise_operacao
                       (id_analise, id_operacao, status, fluxo_montagem,
                        fluxo_saida_estimado, resultado_bruto_estimado)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (novo_id, op.id_operacao, op.status, op.fluxo_montagem,
                 op.fluxo_saida_estimado, op.resultado_bruto_estimado),
            )
            for i, p in enumerate(op.pontas):
                cur.execute(
                    """INSERT INTO cotacoes.analise_ponta
                           (id_analise, id_operacao, ordem, codigo, lado_saida, quantidade,
                            preco_saida_unitario, fonte_preco_saida, preco_saida_em)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (novo_id, op.id_operacao, i, p.codigo, p.lado_saida, p.quantidade,
                     p.preco_saida_unitario, p.fonte_preco_saida, p.preco_saida_em),
                )
        return "criada", novo_id, row[0], h


@router.post(
    "/analises",
    response_model=AnaliseResponse,
    status_code=201,
    dependencies=[Depends(autenticar)],
    responses={200: {"model": AnaliseResponse, "description": "Reenvio idempotente ou duplicada=true (dados iguais à última análise)"},
               409: {"description": "Idempotency-Key já usada com conteúdo diferente"}},
)
def criar_analise(
    req: AnaliseRequest,
    response: Response,
    request: Request,
    tarefas: BackgroundTasks,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
):
    with request.app.state.write_pool.connection() as conn:
        estado, id_, criado_em, h = gravar(conn, idempotency_key, req)
    if estado == "replay":
        if h != hash_conteudo(req):
            raise HTTPException(409, "Idempotency-Key já utilizada com conteúdo diferente")
        response.status_code = 200
    elif estado == "duplicada":
        # dados iguais aos da última análise: nada gravado, nenhum e-mail; devolve a anterior
        response.status_code = 200
        return AnaliseResponse(id_analise=id_, criado_em=criado_em, duplicada=True)
    else:
        # só em análise nova (reenvio idempotente não reenvia e-mail); falha de e-mail não afeta a resposta
        tarefas.add_task(notificar_analise, id_, criado_em, idempotency_key, req)
    return AnaliseResponse(id_analise=id_, criado_em=criado_em)
