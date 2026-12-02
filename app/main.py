from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from psycopg_pool import ConnectionPool

from .analises import router as analises_router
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
    yield
    app.state.pool.close()
    app.state.write_pool.close()


app = FastAPI(title="API de Cotações", version="1.1.0", lifespan=lifespan)
app.include_router(analises_router)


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
