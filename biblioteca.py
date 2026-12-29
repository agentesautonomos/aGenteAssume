"""
Biblioteca de respostas e aprendizado pelo WhatsApp (handoff do Francisco: "Biblioteca de respostas").

- O nicho tem uma biblioteca de modelos (campo "biblioteca" do nicho, no admin).
- A clínica tem as respostas APROVADAS (cl:{slug}:respostas). Só elas entram no prompt.
  No painel (/painel/respostas) o dono adota um modelo como está, edita antes de adotar ou cria do zero.
- No WhatsApp: quando o assistente não sabe, ele escreve [DUVIDA: pergunta]. O responsável recebe a dúvida
  (com a sugestão do modelo, se houver), responde, o assistente leva a resposta ao paciente e pergunta ao
  responsável "Posso responder sempre assim?". Com o sim, vira resposta aprovada, com data e quem aprovou.

Redis:
    cl:{slug}:respostas      hash id -> json {pergunta, resposta, origem, aprovado_em, aprovado_por}
    cl:{slug}:duvidas        hash id -> json {tel, nome, pergunta, sugestao, em, status, resposta}
    cl:{slug}:duvidas_fila   lista de ids esperando o responsável (a mais antiga primeiro)
    cl:{slug}:aprovar        json da última pergunta "posso responder sempre assim?" sem resposta
"""
import asyncio
import json
import re
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import clinicas as CL
import nichos as NI

router = APIRouter()
RE_DUVIDA = re.compile(r"\[\s*D[UÚ]VIDA\s*:?\s*([^\]]*)\]", re.I)
_NAO = re.compile(r"^(nao|n|nao obrigado|melhor nao|nao precisa|negativo|so dessa vez|so desta vez)[.! ]*$")


# ---------- biblioteca do nicho ----------
def modelos_do_nicho(nicho: dict) -> list:
    """Texto do admin -> [{id, pergunta, resposta}]. Aceita blocos 'P: ... / R: ...' ou 'pergunta | resposta'."""
    out, p = [], None
    for linha in (nicho.get("biblioteca") or "").splitlines():
        t = linha.strip()
        if not t:
            continue
        m = re.match(r"^(p|pergunta)\s*[:.)-]\s*(.+)$", t, re.I)
        n = re.match(r"^(r|resposta)\s*[:.)-]\s*(.+)$", t, re.I)
        if m:
            p = m.group(2).strip()
        elif n and p:
            out.append({"pergunta": p, "resposta": n.group(2).strip()})
            p = None
        elif "|" in t:
            a, b = t.split("|", 1)
            if a.strip() and b.strip():
                out.append({"pergunta": a.strip(), "resposta": b.strip()})
    for i, x in enumerate(out):
        x["id"] = f"n{i + 1}"
    return out


# ---------- lacunas: [trechos entre colchetes] que a clínica precisa completar ----------
_LACUNA = re.compile(r"\[[^\]]+\]")


def tem_lacuna(txt: str) -> bool:
    return bool(_LACUNA.search(txt or ""))


AVISO_LACUNA = "Complete ou troque o que está entre [colchetes] antes de salvar."


# ---------- respostas aprovadas da clinica ----------
def aprovadas(slug: str) -> list:
    itens = [json.loads(v) for v in CL.R.hvals(CL.K(slug, "respostas"))]
    return sorted(itens, key=lambda x: x.get("aprovado_em", ""))


def aprovar(slug: str, pergunta: str, resposta: str, por: str, origem: str, rid: str = "") -> dict | None:
    if tem_lacuna(resposta):          # nunca guarda "R$ [valor]": o paciente receberia o colchete
        return None
    rid = rid or secrets.token_hex(4)
    it = {"id": rid, "pergunta": pergunta.strip()[:500], "resposta": resposta.strip()[:2000], "origem": origem,
          "aprovado_em": CL.agora().isoformat(timespec="seconds"), "aprovado_por": por}
    CL.R.hset(CL.K(slug, "respostas"), rid, json.dumps(it, ensure_ascii=False))
    return it


def remover(slug: str, rid: str):
    CL.R.hdel(CL.K(slug, "respostas"), rid)


def bloco_prompt(slug: str) -> list:
    itens = aprovadas(slug)
    if not itens:
        return []
    p = ["", "=== RESPOSTAS APROVADAS PELA CLÍNICA (use quando perguntarem isso, com as suas palavras) ==="]
    for x in itens:
        p.append(f"- Pergunta: {x['pergunta']}\n  Resposta: {x['resposta']}")
    return p


# ---------- duvidas pelo WhatsApp ----------
def tel_responsavel(c: dict) -> str:
    return CL.tel_br(c.get("responsavel_tel") or c.get("recepcao_tel", ""))


def _sugestao(c: dict, pergunta: str) -> str:
    """Modelo da biblioteca do nicho que responde a pergunta (a IA só escolhe o número)."""
    modelos = modelos_do_nicho(NI.nicho_da_clinica(c))
    if not modelos:
        return ""
    lista = "\n".join(f"{i + 1}. {m['pergunta']}" for i, m in enumerate(modelos))
    try:
        v = CL._ia_aux(f"Pergunta de um cliente: \"{pergunta[:300]}\"\n\nPerguntas da biblioteca:\n{lista}\n\n"
                       "Qual item da biblioteca é a mesma pergunta? Responda só JSON {\"item\": <número>} "
                       "ou {\"item\": null} se nenhum for.", CL.K(c["slug"], "tokens", CL.agora().strftime("%Y-%m")), 50)
        i = int((v or {}).get("item") or 0)
    except Exception:
        return ""
    return modelos[i - 1]["resposta"] if 1 <= i <= len(modelos) else ""


async def registrar_duvida(c: dict, tel: str, nome: str, pergunta: str):
    slug = c["slug"]
    sug = await asyncio.to_thread(_sugestao, c, pergunta)
    did = secrets.token_hex(4)
    d = {"id": did, "tel": tel, "nome": nome, "pergunta": pergunta.strip()[:500], "sugestao": sug,
         "em": CL.agora().isoformat(timespec="seconds"), "status": "esperando"}
    CL.R.hset(CL.K(slug, "duvidas"), did, json.dumps(d, ensure_ascii=False))
    CL.R.rpush(CL.K(slug, "duvidas_fila"), did)
    await enviar_proxima(c)


def _texto_duvida(d: dict) -> str:
    quem = d.get("nome") or CL.fmt_tel(d["tel"])
    if d.get("sugestao") and tem_lacuna(d["sugestao"]):
        return (f"Dúvida na conversa com {quem}: {d['pergunta']}\n\nSugestão de resposta: {d['sugestao']}\n\n"
                "Me manda a resposta completa, trocando o que está entre colchetes pelo que vale na sua clínica.")
    if d.get("sugestao"):
        return (f"Dúvida na conversa com {quem}: {d['pergunta']}\n\nSugestão de resposta: {d['sugestao']}\n\n"
                "Responda SIM para eu usar essa, ou me mande a resposta certa.")
    return f"Dúvida na conversa com {quem}: {d['pergunta']}\n\nMe responde aqui do jeito que quiser, que eu passo para ele."


async def enviar_proxima(c: dict):
    """Uma pergunta por vez para o responsável: manda a dúvida mais antiga, se ainda não mandou
    e se não há um "posso responder sempre assim?" esperando."""
    slug = c["slug"]
    if CL.R.get(CL.K(slug, "aprovar")):
        return
    did = CL.R.lindex(CL.K(slug, "duvidas_fila"), 0)
    v = CL.R.hget(CL.K(slug, "duvidas"), did) if did else None
    if not v:
        return
    d = json.loads(v)
    if d.get("enviada") or not tel_responsavel(c):
        return
    d["enviada"] = CL.agora().isoformat(timespec="seconds")
    CL.R.hset(CL.K(slug, "duvidas"), did, json.dumps(d, ensure_ascii=False))
    await CL.enviar_dono(c, tel_responsavel(c), _texto_duvida(d))


def esperando(slug: str) -> list:
    ids = CL.R.lrange(CL.K(slug, "duvidas_fila"), 0, -1)
    vals = CL.R.hmget(CL.K(slug, "duvidas"), ids) if ids else []
    return [json.loads(v) for v in vals if v]


def _texto_para_paciente(c: dict, d: dict, resposta: str) -> str:
    """A resposta do responsável, escrita como mensagem para o paciente (sem inventar nada além dela)."""
    try:
        v = CL._ia_aux(
            f"Você é o atendimento digital da {c.get('nome', 'clínica')} no WhatsApp. O paciente perguntou: "
            f"\"{d['pergunta']}\". A equipe respondeu: \"{resposta[:1500]}\".\n"
            "Escreva a mensagem para o paciente, curta e natural, começando por algo como \"Confirmei aqui:\", "
            "usando só o que a equipe respondeu, sem emoji e sem prometer nada a mais. "
            "Responda só JSON {\"mensagem\": \"...\"}.",
            CL.K(c["slug"], "tokens", CL.agora().strftime("%Y-%m")), 300)
        msg = str((v or {}).get("mensagem") or "").strip()
    except Exception:
        msg = ""
    return msg or f"Confirmei aqui: {resposta.strip()}"


async def responder_duvida(c: dict, texto: str) -> bool:
    """Mensagem do responsável com dúvida esperando: leva a resposta ao paciente e pede aprovação."""
    slug = c["slug"]
    did = CL.R.lindex(CL.K(slug, "duvidas_fila"), 0)
    v = CL.R.hget(CL.K(slug, "duvidas"), did) if did else None
    if not v or not json.loads(v).get("enviada"):
        return False
    d = json.loads(v)
    from dono import eh_sim
    lacuna = tem_lacuna(d.get("sugestao") or "")
    if (lacuna and eh_sim(texto)) or tem_lacuna(texto):
        await CL.enviar_dono(c, tel_responsavel(c), "Preciso da resposta completa: troque o que está entre colchetes "
                                               "pelo que vale na sua clínica e me manda de novo.")
        return True
    CL.R.lpop(CL.K(slug, "duvidas_fila"))
    resposta = d["sugestao"] if (d.get("sugestao") and not lacuna and eh_sim(texto)) else texto.strip()
    msg = await asyncio.to_thread(_texto_para_paciente, c, d, resposta)
    CL.registrar_msg(slug, d["tel"], "assistente", msg)
    await CL.enviar(c, d["tel"], msg)
    d.update({"status": "respondida", "resposta": resposta, "respondida_em": CL.agora().isoformat(timespec="seconds")})
    CL.R.hset(CL.K(slug, "duvidas"), did, json.dumps(d, ensure_ascii=False))
    CL.R.set(CL.K(slug, "aprovar"), json.dumps({"pergunta": d["pergunta"], "resposta": resposta,
                                                "modelo": bool(d.get("sugestao"))}, ensure_ascii=False), ex=7 * 86400)
    await CL.enviar_dono(c, tel_responsavel(c),
                    f"Respondi para {d.get('nome') or CL.fmt_tel(d['tel'])}. Posso responder sempre assim quando perguntarem isso?")
    return True


async def responder_aprovacao(c: dict, texto: str) -> bool:
    """Resposta ao "posso responder sempre assim?". True se era isso."""
    slug = c["slug"]
    v = CL.R.get(CL.K(slug, "aprovar"))
    if not v:
        return False
    from dono import eh_sim, _norm
    if eh_sim(texto):
        a = json.loads(v)
        aprovar(slug, a["pergunta"], a["resposta"], f"WhatsApp {CL.fmt_tel(tel_responsavel(c))}",
                "nicho" if a.get("modelo") else "whatsapp")
        CL.R.delete(CL.K(slug, "aprovar"))
        await CL.enviar_dono(c, tel_responsavel(c), "Combinado. Da próxima vez eu já respondo, sem te chamar.")
        await enviar_proxima(c)
        return True
    if _NAO.match(_norm(texto)):
        CL.R.delete(CL.K(slug, "aprovar"))
        await CL.enviar_dono(c, tel_responsavel(c), "Tudo bem. Se perguntarem de novo, eu te chamo.")
        await enviar_proxima(c)
        return True
    return False


# ---------- painel ----------
def _form_resposta(acao: str, p: str = "", r: str = "", botao: str = "Salvar", extra: str = "") -> str:
    return (f'<form method="post" action="{acao}">{extra}<label>Pergunta</label>'
            f'<input type="text" name="pergunta" value="{CL.esc(p)}" required>'
            f'<label>Resposta</label><textarea name="resposta" required>{CL.esc(r)}</textarea>'
            f'<div style="margin-top:8px"><button class="btn peq">{botao}</button></div></form>')


@router.get("/painel/respostas", response_class=HTMLResponse)
def painel_respostas(editar: str = "", msg: str = "", s: dict = Depends(CL.exigir_login)):
    c = s["clinica"]
    slug = c["slug"]
    ap = aprovadas(slug)
    perguntas_ap = {x["pergunta"].strip().lower() for x in ap}
    modelos = [m for m in modelos_do_nicho(NI.nicho_da_clinica(c)) if m["pergunta"].strip().lower() not in perguntas_ap]
    linhas_ap = "".join(
        f'<div class="item"><div class="q"><b>{CL.esc(x["pergunta"])}</b><small>{CL.esc(x["resposta"])}</small>'
        f'<small class="mono" style="font-size:11.5px">Aprovada {CL.esc(CL.ha_quanto(x.get("aprovado_em", "")))} '
        f'por {CL.esc(x.get("aprovado_por", ""))}</small></div>'
        f'<form class="in" method="post" action="/painel/respostas/{CL.esc(x["id"])}/remover">'
        f'<button class="btn sec peq">Remover</button></form></div>' for x in ap
    ) or '<div class="vazio">Nenhuma ainda. Adote as sugestões abaixo ou crie uma.</div>'
    linhas_mod = ""
    for m in modelos:
        if editar == m["id"]:
            linhas_mod += f'<div class="item" style="display:block">{_form_resposta("/painel/respostas/nova", m["pergunta"], m["resposta"], "Adotar editada", "<input type=hidden name=origem value=nicho>")}</div>'
            continue
        if tem_lacuna(m["resposta"]):         # tem [colchete] para a clinica completar: so editando
            linhas_mod += (f'<div class="item"><div class="q"><b>{CL.esc(m["pergunta"])}</b><small>{CL.esc(m["resposta"])}</small>'
                           f'<small style="font-size:12px">Complete o que está entre colchetes.</small></div>'
                           f'<a class="btn peq" href="/painel/respostas?editar={CL.esc(m["id"])}">Completar</a></div>')
            continue
        linhas_mod += (f'<div class="item"><div class="q"><b>{CL.esc(m["pergunta"])}</b><small>{CL.esc(m["resposta"])}</small></div>'
                       f'<form class="in" method="post" action="/painel/respostas/adotar/{CL.esc(m["id"])}">'
                       f'<button class="btn peq">Adotar</button></form> '
                       f'<a class="btn sec peq" href="/painel/respostas?editar={CL.esc(m["id"])}">Editar</a></div>')
    esp = "".join(f'<div class="item"><div class="q"><b>{CL.esc(d["pergunta"])}</b>'
                  f'<small>{CL.esc(d.get("nome") or CL.fmt_tel(d["tel"]))}, {CL.esc(CL.ha_quanto(d["em"]))}</small></div></div>'
                  for d in esperando(slug))
    aviso = f'<div class="aviso">{CL.esc(msg)}</div>' if msg else ""
    corpo = f"""{aviso}<div class="cab"><div><h1>Respostas</h1>
      <p>O assistente só responde o que está na ficha ou aqui. O resto ele pergunta para você uma vez, pelo WhatsApp.</p></div></div>
    {'<div class="card"><h2>Esperando a sua resposta no WhatsApp</h2>' + esp + '</div>' if esp else ''}
    <div class="card"><h2>Aprovadas</h2>{linhas_ap}</div>
    {'<div class="card"><h2>Sugestões para o seu negócio</h2>' + linhas_mod + '</div>' if linhas_mod else ''}
    <div class="card"><h2>Nova pergunta e resposta</h2>{_form_resposta("/painel/respostas/nova")}</div>"""
    return CL.html_resp(CL.pagina("Respostas", corpo, s, "respostas"))


def _quem(s: dict) -> str:
    u = s.get("usuario") or {}
    return u.get("nome") or u.get("email") or "painel"


@router.post("/painel/respostas/nova")
def painel_resposta_nova(pergunta: str = Form(""), resposta: str = Form(""), origem: str = Form("painel"),
                         s: dict = Depends(CL.exigir_login)):
    if tem_lacuna(resposta):
        return RedirectResponse("/painel/respostas?msg=" + quote(AVISO_LACUNA), status_code=303)
    if pergunta.strip() and resposta.strip():
        aprovar(s["clinica"]["slug"], pergunta, resposta, _quem(s), "nicho" if origem == "nicho" else "painel")
    return RedirectResponse("/painel/respostas?msg=" + quote("Salvo. O assistente já usa na próxima mensagem."), status_code=303)


@router.post("/painel/respostas/adotar/{mid}")
def painel_resposta_adotar(mid: str, s: dict = Depends(CL.exigir_login)):
    m = next((x for x in modelos_do_nicho(NI.nicho_da_clinica(s["clinica"])) if x["id"] == mid), None)
    if m and tem_lacuna(m["resposta"]):
        return RedirectResponse(f"/painel/respostas?editar={mid}&msg=" + quote(AVISO_LACUNA), status_code=303)
    if m:
        aprovar(s["clinica"]["slug"], m["pergunta"], m["resposta"], _quem(s), "nicho")
    return RedirectResponse("/painel/respostas", status_code=303)


@router.post("/painel/respostas/{rid}/remover")
def painel_resposta_remover(rid: str, s: dict = Depends(CL.exigir_login)):
    remover(s["clinica"]["slug"], rid)
    return RedirectResponse("/painel/respostas", status_code=303)
