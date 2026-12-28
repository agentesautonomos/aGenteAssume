"""Admin: Parte 1 do prompt (global) e cadastro de nichos (Parte 2, Parte 3 e campos do nicho). Ver nichos.py."""
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

import nichos as NI
from clinicas import esc, exigir_admin, html_resp, listar_clinicas, pagina

router = APIRouter()

ROTULOS_TEXTOS = {
    "parte2": ("Parte 2: fluxo de prospecção (.txt)", "aga-bot-parte-2-fluxo-dentistas.txt"),
    "parte3": ("Parte 3 · Manual: clínicas de verdade e número de vendas (.txt)", "aga-bot-parte-3-manual-dentistas.txt"),
    "parte3_demo": ("Parte 3 · Demonstração: só o número de vendas (.txt)", "aga-bot-parte-3-demonstracao-dentistas.txt"),
    "perguntas_ativacao": ("Perguntas da ativação (uma por linha, na ordem dos 7 temas)", ""),
    "isca": ("Isca da prospecção: a pergunta que o sistema manda no lugar de um cliente", ""),
    "perguntas_extras": ("Perguntas extras da isca (uma por linha, na ordem)", ""),
    "resposta_isca": ("Primeira resposta: como o cliente da isca teria sido atendido", ""),
    "biblioteca": ("Biblioteca de respostas do nicho (blocos \"P: pergunta\" e \"R: resposta\", ou \"pergunta | resposta\" por linha)", ""),
}


async def _texto_do_form(f, campo: str) -> str:
    """Arquivo .txt enviado tem preferência sobre o texto colado."""
    arq = f.get(campo + "_arquivo")
    if arq is not None and hasattr(arq, "read"):
        dados = await arq.read()
        if dados:
            return dados.decode("utf-8", errors="replace").strip()
    return str(f.get(campo, "")).replace("\r\n", "\n").strip()


def _clinicas_do_nicho(nid: str) -> list:
    return [c for c in listar_clinicas() if (c.get("nicho") or NI.NICHO_PADRAO) == nid]


def _baixar(texto: str, nome: str) -> PlainTextResponse:
    return PlainTextResponse(texto, headers={"Content-Disposition": f'attachment; filename="{nome}"'})


@router.get("/admin/nichos", response_class=HTMLResponse)
def admin_nichos(msg: str = "", admin: str = Depends(exigir_admin)):
    p1 = NI.obter_parte1()
    linhas = "".join(
        f"<tr><td><b><a href='/admin/nichos/{esc(n['id'])}'>{esc(n.get('nome') or n['id'])}</a></b></td>"
        f"<td>{'sim' if (n.get('parte2') or '').strip() else '<b>falta</b>'}</td>"
        f"<td>{'sim' if (n.get('parte3') or '').strip() else '<b>falta</b>'}</td>"
        f"<td>{'sim' if (n.get('parte3_demo') or '').strip() else '<b>falta</b>'}</td>"
        f"<td>{len(_clinicas_do_nicho(n['id']))}</td></tr>" for n in NI.listar_nichos())
    aviso = f'<div class="aviso">{esc(msg)}</div>' if msg else ""
    corpo = f"""<p style="margin-bottom:12px"><a href="/admin/clinicas">Clínicas</a> · <a href="/admin/prompt">Prompt principal (vendas)</a></p>{aviso}
    <form method="post" action="/admin/nichos/parte1" enctype="multipart/form-data" class="card">
      <h2>Parte 1: tom e diretriz geral (vale para todos os nichos)</h2>
      <p style="font-size:13px;color:var(--txt2)">Entra no começo do prompt do atendimento das clínicas e do número de vendas.
      <code>{{negócio}}</code> vira o nome da clínica (no número de vendas, "A Gente Assume").
      Vazio: o atendimento usa o texto de tom que já existia no código.</p>
      <textarea name="parte1" rows="14" style="width:100%;font-family:monospace;font-size:13px">{esc(p1)}</textarea>
      <label>Ou suba o arquivo (aga-bot-parte-1-tom.txt)</label><input type="file" name="parte1_arquivo" accept=".txt,text/plain">
      <div style="margin-top:10px"><button class="btn">Salvar Parte 1</button>
      {'<a class="btn sec" href="/admin/nichos/parte1/baixar">Baixar .txt</a>' if p1 else ''}</div></form>
    <div class="card"><h2>Nichos</h2>
      <table><tr><th>Nicho</th><th>Parte 2</th><th>Parte 3 · Manual</th><th>Parte 3 · Demonstração</th><th>Clínicas</th></tr>{linhas}</table></div>
    <form method="post" action="/admin/nichos/novo" class="card"><h2>Novo nicho</h2>
      <label>Nome do nicho, no plural</label><input type="text" name="nome" required placeholder="oficinas mecânicas">
      <div style="margin-top:10px"><button class="btn sec">Criar</button></div></form>"""
    return html_resp(pagina("Nichos e prompt", corpo))


@router.post("/admin/nichos/parte1")
async def admin_parte1(request: Request, admin: str = Depends(exigir_admin)):
    f = await request.form()
    NI.salvar_parte1(await _texto_do_form(f, "parte1"))
    return RedirectResponse("/admin/nichos?msg=" + quote("Parte 1 salva. Já vale na próxima mensagem."), status_code=303)


@router.get("/admin/nichos/parte1/baixar")
def admin_parte1_baixar(admin: str = Depends(exigir_admin)):
    return _baixar(NI.obter_parte1(), "aga-bot-parte-1-tom.txt")


@router.post("/admin/nichos/novo")
async def admin_nicho_novo(request: Request, admin: str = Depends(exigir_admin)):
    f = await request.form()
    nome = str(f.get("nome", "")).strip()
    nid = NI.nicho_id(nome)
    if not nid:
        return RedirectResponse("/admin/nichos?msg=" + quote("Escreva o nome do nicho."), status_code=303)
    if not NI.R.sismember("cl:nichos", nid) and nid != NI.NICHO_PADRAO:
        NI.salvar_nicho({"id": nid, "nome": nome})
    return RedirectResponse(f"/admin/nichos/{nid}", status_code=303)


@router.get("/admin/nichos/{nid}", response_class=HTMLResponse)
def admin_nicho(nid: str, msg: str = "", admin: str = Depends(exigir_admin)):
    n = NI.obter_nicho(nid)
    if not n:
        raise HTTPException(status_code=404)
    campos = "".join(
        f'<div><label>{esc(rot)}</label><input type="text" name="{ch}" value="{esc(n.get(ch, ""))}" placeholder="{esc(ex)}"></div>'
        for ch, (rot, ex) in NI.CAMPOS.items())
    textos = "".join(
        f'<h3 style="font-size:15px;margin-top:16px">{esc(rot)}</h3>'
        f'<textarea name="{ch}" rows="12" style="width:100%;font-family:monospace;font-size:13px">{esc(n.get(ch, ""))}</textarea>'
        + (f'<label>Ou suba o arquivo ({esc(arq)})</label><input type="file" name="{ch}_arquivo" accept=".txt,text/plain">'
           + (f' <a class="btn sec peq" href="/admin/nichos/{esc(nid)}/baixar/{ch}">Baixar .txt</a>' if n.get(ch) else '')
           if arq else "")
        for ch, (rot, arq) in ROTULOS_TEXTOS.items())
    cls = ", ".join(esc(c["nome"]) for c in _clinicas_do_nicho(nid)) or "nenhuma"
    apagar = "" if nid == NI.NICHO_PADRAO else (
        f'<form method="post" action="/admin/nichos/{esc(nid)}/apagar" class="card"><h2>Apagar nicho</h2>'
        '<label><input type="checkbox" name="confirmar" value="1" required> Confirmo apagar este nicho e os prompts dele</label>'
        '<div style="margin-top:10px"><button class="btn sec">Apagar</button></div></form>')
    aviso = f'<div class="aviso">{esc(msg)}</div>' if msg else ""
    corpo = f"""<p style="margin-bottom:12px"><a href="/admin/nichos">Nichos</a></p>{aviso}
    <form method="post" action="/admin/nichos/{esc(nid)}" enctype="multipart/form-data" class="card">
      <h2>{esc(n.get('nome') or nid)}</h2>
      <p style="font-size:13px;color:var(--txt2)">Clínicas neste nicho: {cls}. Trocar a Parte 3 · Manual muda o atendimento de todas elas;
      a ficha de cada clínica (Configurações do painel) continua como está.
      A Parte 2 vira o script de prospecção do nicho (arquivo <code>nicho_{esc(nid)}</code>).</p>
      <div class="grid2">{campos}</div>{textos}
      <div style="margin-top:12px"><button class="btn">Salvar nicho</button></div></form>{apagar}"""
    return html_resp(pagina(f"Nicho {n.get('nome') or nid}", corpo))


@router.post("/admin/nichos/{nid}")
async def admin_nicho_salvar(nid: str, request: Request, admin: str = Depends(exigir_admin)):
    n = NI.obter_nicho(nid)
    if not n:
        raise HTTPException(status_code=404)
    f = await request.form()
    for ch in NI.CAMPOS:
        n[ch] = str(f.get(ch, "")).strip()[:200]
    for ch in NI.TEXTOS:
        n[ch] = await _texto_do_form(f, ch)
    NI.salvar_nicho(n)
    return RedirectResponse(f"/admin/nichos/{nid}?msg=" + quote("Salvo. Já vale na próxima mensagem."), status_code=303)


@router.get("/admin/nichos/{nid}/baixar/{campo}")
def admin_nicho_baixar(nid: str, campo: str, admin: str = Depends(exigir_admin)):
    n = NI.obter_nicho(nid)
    if not n or campo not in ROTULOS_TEXTOS:
        raise HTTPException(status_code=404)
    return _baixar(n.get(campo, ""), ROTULOS_TEXTOS[campo][1].replace("dentistas", nid) or f"{campo}-{nid}.txt")


@router.post("/admin/nichos/{nid}/apagar")
async def admin_nicho_apagar(nid: str, request: Request, admin: str = Depends(exigir_admin)):
    f = await request.form()
    if nid == NI.NICHO_PADRAO or not f.get("confirmar"):
        return RedirectResponse(f"/admin/nichos/{nid}", status_code=303)
    if _clinicas_do_nicho(nid):
        return RedirectResponse(f"/admin/nichos/{nid}?msg=" + quote("Há clínicas neste nicho. Mude o nicho delas antes."),
                                status_code=303)
    NI.apagar_nicho(nid)
    return RedirectResponse("/admin/nichos?msg=" + quote("Nicho apagado."), status_code=303)
