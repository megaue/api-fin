import logging

import httpx

from .config import settings

log = logging.getLogger("notificacao")


def montar_payload(id_, criado_em, chave, req) -> dict:
    linhas = [
        f"Análise recebida: {id_}",
        f"Idempotency-Key: {chave}",
        f"Recebida em: {criado_em}",
        f"Período: {req.periodo.inicio} → {req.periodo.fim}",
        f"Operações: {len(req.operacoes)}",
        "",
    ]
    for op in req.operacoes:
        linhas.append(f"- {op.id_operacao}: status={op.status}, montagem={op.fluxo_montagem}, "
                      f"saída={op.fluxo_saida_estimado}, resultado={op.resultado_bruto_estimado}")
    nome = settings.locaweb_api_from_name.replace('"', "").replace("\\", "")
    return {
        "subject": f"[api-fin] Análise de opções recebida ({len(req.operacoes)} operações)",
        "from": f'"{nome}" <{settings.locaweb_api_from_email}>',
        "to": settings.email_destino,
        "headers": {"Content-Type": "text/plain; charset=utf-8"},
        "body": "\n".join(linhas),
    }


def notificar_analise(id_, criado_em, chave, req) -> None:
    """Envia o aviso pela API da Locaweb. Nunca levanta exceção: a análise já foi gravada."""
    if not settings.locaweb_api_token:
        log.warning("LOCAWEB_API_TOKEN não configurado: e-mail da análise %s não enviado", id_)
        return
    try:
        r = httpx.post(
            f"{settings.locaweb_api_base_url}/messages",
            headers={"x-auth-token": settings.locaweb_api_token},
            json=montar_payload(id_, criado_em, chave, req),
            timeout=15,
        )
        if r.status_code // 100 != 2:
            log.error("Locaweb respondeu HTTP %s ao enviar e-mail da análise %s: %s",
                      r.status_code, id_, r.text[:300])
    except Exception:
        log.exception("falha ao enviar e-mail da análise %s", id_)
