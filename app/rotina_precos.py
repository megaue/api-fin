"""Agendador diário, dentro da própria API: strike e vencimento pela B3 e depois preços pela Mais Retorno."""
import logging
import threading
from datetime import date, datetime

from psycopg.types.json import Jsonb

from .b3_cotahist import B3Error, completar_pela_b3
from .config import settings
from .mais_retorno import TZ, atualizar

log = logging.getLogger("rotina_precos")
ROTINA = "precos"
INTERVALO_S = 60
ESPERA_ERRO_S = 600


def reservar(conectar, dia: date) -> bool:
    """True para um único processo por dia (chave primária em rotina_execucao)."""
    with conectar() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO cotacoes.rotina_execucao (rotina, dia) VALUES (%s, %s) ON CONFLICT DO NOTHING "
                    "RETURNING dia", (ROTINA, dia))
        return cur.fetchone() is not None


def executar(conectar, dia: date) -> None:
    completados, erros = [], []
    try:  # antes dos preços: o cadastro completo tira as séries vencidas da fila. Falha aqui não impede os preços
        completados = completar_pela_b3(conectar, dia)
    except Exception as e:
        log.warning("b3_cadastro_falhou dia=%s motivo=%s", dia, e, exc_info=not isinstance(e, B3Error))
        erros.append(str(e) if isinstance(e, B3Error) else f"{type(e).__name__}: {e}")
    try:
        res = atualizar(conectar)
    except Exception as e:  # a thread não pode morrer; a rotina volta no dia seguinte
        log.exception("rotina_precos_falhou dia=%s", dia)
        res = {"erros": [f"{type(e).__name__}: {e}"]}
    res |= {"cadastro_completado": completados, "erros": erros + res["erros"]}
    with conectar() as conn, conn.cursor() as cur:
        cur.execute("UPDATE cotacoes.rotina_execucao SET terminado_em = now(), resultado = %s WHERE rotina = %s AND dia = %s",
                    (Jsonb(res), ROTINA, dia))
    log.info("rotina_precos_terminada dia=%s atualizados=%d cadastros=%d erros=%s", dia,
             len(res.get("atualizados", [])), len(completados), res["erros"])


def verificar(conectar, agora: datetime, ultimo: date | None) -> date | None:
    """Executa se já passou do horário e hoje ainda não foi tratado; devolve o último dia tratado por este processo."""
    agora = agora.astimezone(TZ)
    if agora.date() == ultimo or agora.time() < settings.mais_retorno_horario:
        return ultimo
    if reservar(conectar, agora.date()):
        executar(conectar, agora.date())
    return agora.date()


def _laco(conectar, parar: threading.Event) -> None:
    ultimo, espera = None, 0
    while not parar.wait(espera):
        espera = INTERVALO_S
        try:
            ultimo = verificar(conectar, datetime.now(TZ), ultimo)
        except Exception:
            log.exception("rotina_precos_sem_banco")
            espera = ESPERA_ERRO_S


def iniciar(conectar):
    """Liga o agendador (se houver token) e devolve a função que o desliga."""
    parar = threading.Event()
    if settings.mais_retorno_token:
        threading.Thread(target=_laco, args=(conectar, parar), name="rotina-precos", daemon=True).start()
    return parar.set
