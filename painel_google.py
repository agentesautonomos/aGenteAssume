"""Painel: botão "Integrar com o Google Agenda" na Agenda (opcional). Ver google_agenda.py."""
import os
import secrets
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, Form
from fastapi.responses import RedirectResponse

import agenda as AG
import clinicas as CL
import google_agenda as GA

router = APIRouter()


def _retorno() -> str:
    return (os.environ.get("APP_URL") or CL.BASE_URL).rstrip("/") + "/painel/google/retorno"


def card(slug: str, profs: list) -> str:
    """Card no fim da Agenda. Sem as variáveis do Google no servidor, não aparece."""
    if not GA.disponivel():
        return ""
    d = GA.dados(slug)
    if not d.get("refresh_token"):
        erro = f'<p style="font-size:13px;color:#9b1c1c">{CL.esc(d["erro"])}</p>' if d.get("erro") else ""
        return (f'<div class="card"><h2>Google Agenda</h2>{erro}<p style="font-size:14px">A agenda da clínica continua aqui. '
                'Se você usa o Google Agenda, conecte: as consultas aparecem lá, e o que você marcar lá deixa o horário '
                'ocupado aqui.</p><a class="btn sec" href="/painel/google/conectar">Integrar com o Google Agenda</a></div>')
    opts = '<option value="">Todos os profissionais</option>' + "".join(
        f'<option value="{CL.esc(p["id"])}"{" selected" if p["id"] == d.get("prof_id") else ""}>Só {CL.esc(p["nome"])}</option>'
        for p in profs)
    return (f'<div class="card"><h2>Google Agenda</h2><p style="font-size:14px">Conectado'
            f'{" com " + CL.esc(d["email"]) if d.get("email") else ""}. As consultas vão para o Google, e os compromissos '
            'de lá ocupam o horário aqui.</p>'
            f'<form method="post" action="/painel/google/prof" style="margin-top:8px"><label>Os compromissos do Google ocupam o horário de</label>'
            f'<select name="prof">{opts}</select> <button class="btn sec peq">Salvar</button></form>'
            '<form method="post" action="/painel/google/desconectar" style="margin-top:8px">'
            '<button class="btn sec peq">Desconectar o Google Agenda</button></form></div>')


@router.get("/painel/google/conectar")
def conectar(s: dict = Depends(CL.exigir_login)):
    if not GA.disponivel():
        return RedirectResponse("/painel/agenda", status_code=303)
    estado = secrets.token_urlsafe(24)
    CL.R.set(f"cl:google_estado:{estado}", s["clinica"]["slug"], ex=900)
    return RedirectResponse(GA.url_autorizacao(_retorno(), estado), status_code=303)


@router.get("/painel/google/retorno")
def retorno(tarefas: BackgroundTasks, code: str = "", state: str = "", error: str = "",
            s: dict = Depends(CL.exigir_login)):
    slug = s["clinica"]["slug"]
    dono_estado = CL.R.get(f"cl:google_estado:{state}") if state else None
    CL.R.delete(f"cl:google_estado:{state}")
    if error or not code or dono_estado != slug:
        msg = "O Google Agenda não foi conectado." + (" Você recusou o acesso." if error == "access_denied" else "")
        return RedirectResponse("/painel/agenda?erro=" + quote(msg), status_code=303)
    erro = GA.trocar_codigo(slug, code, _retorno())
    if erro:
        return RedirectResponse("/painel/agenda?erro=" + quote(f"Não deu para conectar o Google Agenda: {erro}"), status_code=303)
    tarefas.add_task(AG.enviar_ao_google, slug)          # consultas que ja estavam marcadas
    return RedirectResponse("/painel/agenda?msg=" + quote("Google Agenda conectado."), status_code=303)


@router.post("/painel/google/prof")
def prof(prof: str = Form(""), s: dict = Depends(CL.exigir_login)):
    GA.escolher_prof(s["clinica"]["slug"], prof)
    return RedirectResponse("/painel/agenda?msg=" + quote("Salvo."), status_code=303)


@router.post("/painel/google/desconectar")
def desconectar(s: dict = Depends(CL.exigir_login)):
    GA.desconectar(s["clinica"]["slug"])
    return RedirectResponse("/painel/agenda?msg=" + quote("Google Agenda desconectado."), status_code=303)
