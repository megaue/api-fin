import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from psycopg_pool import ConnectionPool

from .analises import router as analises_router
from .encerramento import router as encerramento_router
from .margem_rotas import router as margem_router
from .opcoes import router as opcoes_router
from .painel import pagina as painel_pagina, router as painel_router
from .posicoes import router as posicoes_router
from .rotina_mt import iniciar as iniciar_mt
from .rotina_precos import iniciar as iniciar_rotina_precos
from .config import settings
from .schemas import CotacaoRequest, CotacaoResponse
from .service import consultar, resolver_periodo


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = ConnectionPool(
        settings.database_url,
        min_size=1,
        max_size=settings.pool_max_size,
        kwargs={"options": "-c default_transaction_read_only=on", "connect_timeout": 10},
        open=True,
    )
    app.state.write_pool = ConnectionPool(
        settings.database_url,
        min_size=0,
        max_size=2,
        kwargs={"connect_timeout": 10},
        open=True,
    )
    parar_rotina = iniciar_rotina_precos(app.state.write_pool.connection)
    parar_mt = iniciar_mt(app.state.write_pool.connection)
    yield
    parar_mt()
    parar_rotina()
    app.state.pool.close()
    app.state.write_pool.close()


# uvicorn só configura os próprios loggers; sem isso os INFO do app não aparecem
_h = logging.StreamHandler()
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
_log_notif = logging.getLogger("notificacao")
if not _log_notif.handlers:
    _log_notif.addHandler(_h)
_log_notif.setLevel(logging.INFO)
_log_notif.propagate = False
_log_margem = logging.getLogger("margem")
if not _log_margem.handlers:
    _log_margem.addHandler(_h)
_log_margem.setLevel(logging.INFO)
_log_margem.propagate = False
for _nome in ("mais_retorno", "rotina_precos", "rotina_mt"):
    _log = logging.getLogger(_nome)
    if not _log.handlers:
        _log.addHandler(_h)
    _log.setLevel(logging.INFO)
    _log.propagate = False

app = FastAPI(title="API de Cotações", version="1.1.0", lifespan=lifespan)
app.include_router(analises_router)
app.include_router(opcoes_router)
app.include_router(encerramento_router)
app.include_router(painel_pagina)
app.include_router(painel_router)
app.include_router(posicoes_router)
app.include_router(margem_router)


@app.get("/health")
def health():
    with app.state.pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/cotacoes", response_model=CotacaoResponse)
def cotacoes(req: CotacaoRequest):
    if len(req.codigos) > settings.max_codigos:
        raise HTTPException(422, f"máximo de {settings.max_codigos} códigos por consulta")
    inicio, fim = resolver_periodo(req)
    if (fim - inicio).days > settings.max_janela_dias:
        raise HTTPException(422, f"janela máxima de {settings.max_janela_dias} dias")
    with app.state.pool.connection() as conn:
        return consultar(conn, req, inicio, fim)
