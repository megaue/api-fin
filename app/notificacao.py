import re
import logging
from datetime import datetime
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

import httpx

from .config import settings

log = logging.getLogger("notificacao")


FUSO = ZoneInfo("America/Sao_Paulo")
VERDE, VERMELHO, CINZA = "#15803d", "#b91c1c", "#6b7280"


def _num(v: Decimal | None, moeda: str = "") -> str:
    if v is None:
        return "—"
    txt = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{moeda} {txt}".strip()


def _cor(v: Decimal | None) -> str:
    if v is None or v == 0:
        return CINZA
    return VERDE if v > 0 else VERMELHO


def _pct(resultado: Decimal | None, montagem: Decimal) -> Decimal | None:
    """Ganho/perda sobre o valor montado (em módulo)."""
    if resultado is None or montagem == 0:
        return None
    return resultado / abs(montagem) * 100


def _pct_txt(p: Decimal | None) -> str:
    if p is None:
        return "—"
    return f"{p:+.2f}%".replace(".", ",")


def _dt(v) -> str:
    if isinstance(v, datetime):
        return v.astimezone(FUSO).strftime("%d/%m/%Y %H:%M:%S")
    return str(v)


def _td(txt, cor=None, bold=False, align="right") -> str:
    est = f"padding:8px 12px;border-bottom:1px solid #e5e7eb;text-align:{align};"
    if cor:
        est += f"color:{cor};"
    if bold:
        est += "font-weight:bold;"
    return f'<td style="{est}">{txt}</td>\n'


def _comentario_html(txt) -> str:
    """Comentário em texto livre: parágrafos (linha em branco), quebras simples,
    listas ('- ', '* ', '• ') e títulos curtos terminados em ':' em negrito."""
    if not txt:
        return ""
    blocos = []
    for par in re.split(r"\n\s*\n", txt.replace("\r\n", "\n").strip()):
        linhas = [l.rstrip() for l in par.split("\n") if l.strip()]
        itens = [re.sub(r"^\s*([-*•]|\d+[.)])\s+", "", l) for l in linhas]
        if all(re.match(r"^\s*([-*•]|\d+[.)])\s+", l) for l in linhas):
            lis = "".join(f'<li style="margin:2px 0">{escape(i)}</li>' for i in itens)
            blocos.append(f'<ul style="margin:6px 0 10px;padding-left:20px">{lis}</ul>')
            continue
        html = []
        for l in linhas:
            e = escape(l.strip())
            if len(l) <= 80 and l.rstrip().endswith(":"):
                e = f"<strong>{e}</strong>"
            html.append(e)
        blocos.append(f'<p style="margin:0 0 10px">{"<br>".join(html)}</p>')
    return ('<div style="margin-top:20px;padding:12px 16px;background:#f9fafb;border:1px solid #e5e7eb;'
            'border-left:4px solid #6b7280;font-size:14px;line-height:1.5;color:#111827">'
            '<div style="font-size:12px;font-weight:bold;color:#6b7280;text-transform:uppercase;'
            'letter-spacing:.5px;margin-bottom:8px">Comentário da análise</div>'
            + "".join(blocos) + '</div>')


def montar_html(id_, criado_em, chave, req) -> str:
    m = req.moeda
    linhas, tot_mont, tot_saida, tot_res, tot_base = [], Decimal(0), Decimal(0), Decimal(0), Decimal(0)
    for op in req.operacoes:
        pct = _pct(op.resultado_bruto_estimado, op.fluxo_montagem)
        ok = op.status == "estimativa"
        if ok:
            tot_mont += op.fluxo_montagem
            tot_saida += op.fluxo_saida_estimado
            tot_res += op.resultado_bruto_estimado
            tot_base += abs(op.fluxo_montagem)
        badge = (f'<span style="color:{VERDE if ok else CINZA}">● estimativa</span>' if ok
                 else f'<span style="color:{CINZA}">● dados insuficientes</span>')
        tickers = " · ".join(escape(p.codigo) for p in op.pontas)
        rotulo = (f'{escape(op.id_operacao)}<br><span style="font-weight:normal;font-size:12px;'
                  f'color:{CINZA}">{tickers}</span>')
        linhas.append("<tr>\n" + _td(rotulo, align="left", bold=True)
                      + _td(_num(op.fluxo_montagem), _cor(op.fluxo_montagem))
                      + _td(_num(op.fluxo_saida_estimado), _cor(op.fluxo_saida_estimado))
                      + _td(_num(op.resultado_bruto_estimado), _cor(op.resultado_bruto_estimado), True)
                      + _td(_pct_txt(pct), _cor(pct), True)
                      + _td(badge, align="left") + "</tr>\n")
    pct_tot = (tot_res / tot_base * 100) if tot_base else None
    rodape = ('<tr style="background:#f3f4f6">\n' + _td("Total (somente estimativas)", align="left", bold=True)
              + _td(_num(tot_mont), _cor(tot_mont), True) + _td(_num(tot_saida), _cor(tot_saida), True)
              + _td(_num(tot_res), _cor(tot_res), True) + _td(_pct_txt(pct_tot), _cor(pct_tot), True)
              + _td("", align="left") + "</tr>\n")
    th = "padding:10px 12px;background:#111827;color:#fff;font-size:12px;text-transform:uppercase;"
    cab = "".join(f'<th style="{th}text-align:{al}">{t}</th>\n' for t, al in [
        ("Operação", "left"), ("Montagem", "right"), ("Saída estimada", "right"),
        ("Resultado", "right"), ("% s/ montagem", "right"), ("Status", "left")])
    return f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#111827;max-width:820px">
<h2 style="margin:0 0 4px">Análise de opções recebida</h2>
<p style="margin:0 0 16px;color:#6b7280;font-size:13px">
Período: {_dt(req.periodo.inicio)} → {_dt(req.periodo.fim)} (Brasília) · Moeda: {escape(m)}<br>
Recebida em: {_dt(criado_em)} · {len(req.operacoes)} operações</p>
<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%;font-size:14px;border:1px solid #e5e7eb">
<thead><tr>{cab}</tr></thead><tbody>{"".join(linhas)}{rodape}</tbody></table>
{_comentario_html(req.comentario_analise)}
</div>"""


def montar_payload(id_, criado_em, chave, req) -> dict:
    nome = settings.locaweb_api_from_name.replace('"', "").replace("\\", "")
    return {
        "subject": f"[api-fin] Análise de opções recebida ({len(req.operacoes)} operações)",
        "from": f'"{nome}" <{settings.locaweb_api_from_email}>',
        "to": settings.email_destino,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": montar_html(id_, criado_em, chave, req),
    }


def notificar_analise(id_, criado_em, chave, req) -> None:
    """Envia o aviso pela API da Locaweb. Nunca levanta exceção: a análise já foi gravada."""
    destino = settings.email_destino
    if not settings.locaweb_api_token:
        log.warning("email_nao_enviado motivo=token_ausente id_analise=%s destino=%s", id_, destino)
        return
    log.info("email_enviando id_analise=%s destino=%s", id_, destino)
    try:
        r = httpx.post(
            f"{settings.locaweb_api_base_url}/messages",
            headers={"x-auth-token": settings.locaweb_api_token},
            json=montar_payload(id_, criado_em, chave, req),
            timeout=15,
        )
        if r.status_code // 100 == 2:
            log.info("email_enviado id_analise=%s destino=%s http=%s location=%s",
                     id_, destino, r.status_code, r.headers.get("location", ""))
        else:
            log.error("email_falhou id_analise=%s destino=%s http=%s resposta=%s",
                      id_, destino, r.status_code, r.text[:300])
    except Exception:
        log.exception("email_falhou id_analise=%s destino=%s", id_, destino)
