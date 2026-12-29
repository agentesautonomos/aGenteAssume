"""
Oportunidades (handoff do Francisco): o assistente percebe momentos em que uma ação do dono pode virar receita.

1. O assistente marca o caso com [OPORTUNIDADE: chave | detalhe] (a linha não vai para o paciente).
   Na primeira semana de cada gatilho, só contamos.
2. No resumo de sábado, sugerimos UMA regra ao dono, com o número de casos.
3. Com o sim do dono, a regra entra no prompt daquela clínica. Com o não, não sugerimos de novo.

[AVISAR: texto] manda um aviso ao responsável sem pausar a conversa (usado pelas regras aceitas).

Redis: cl:{slug}:oport:{chave}  zset tel -> quando
       cl:{slug}:oport_estado    hash chave -> aceita | recusada
       cl:{slug}:oport_pergunta  chave da sugestão esperando resposta do dono
"""
import re
from datetime import timedelta

import clinicas as CL

RE_OPORT = re.compile(r"\[\s*OPORTUNIDADE\s*:?\s*([^\]]*)\]", re.I)
RE_AVISAR = re.compile(r"\[\s*AVISAR\s*:?\s*([^\]]*)\]", re.I)

# chave: (sinal na conversa, sugestão ao dono com {n}, regra aplicada quando o dono aceita)
GATILHOS = {
    "pressa": ("o paciente quer antes do que a agenda permite",
               "{n} pacientes queriam um horário antes do que a agenda permitia. Quer que eu te avise na hora quando "
               "isso acontecer, para você decidir se abre um horário extra?",
               "Quando o paciente quiser um horário antes do que a agenda permite, ofereça o mais cedo que houver e "
               "inclua [AVISAR: paciente com pressa, quer antes de <dia>]."),
    "valor_alto": ("pergunta o preço de um tratamento de valor maior mais de uma vez, ou pede fotos de resultado",
                   "{n} pacientes mostraram interesse alto em tratamentos de valor maior. Quer que eu te avise na hora, "
                   "para você mandar um áudio pessoal? Costuma fechar mais.",
                   "Quando o paciente mostrar interesse alto num tratamento de valor maior, siga atendendo e inclua "
                   "[AVISAR: interesse alto em <tratamento>]."),
    "grupo": ("o pedido é para mais de uma pessoa (\"pra mim e pro meu filho\")",
              "{n} pedidos foram para mais de uma pessoa. Quer que eu ofereça horários em sequência nesses casos?",
              "Quando o pedido for para mais de uma pessoa, ofereça horários em sequência, um logo depois do outro."),
    "nao_atende": ("pede um serviço que o negócio não faz",
                   "{n} pessoas pediram um serviço que vocês não fazem ({detalhe}). Fica a informação para você.",
                   ""),
    "urgencia_fora": ("urgência fora do horário (dor, sangramento à noite ou no fim de semana)",
                      "{n} urgências chegaram fora do horário. Quer que eu te avise na hora nesses casos?",
                      "Em urgência fora do horário de atendimento, além de orientar, inclua [AVISAR: urgência fora do horário]."),
    "indicacao": ("veio por indicação ou referência (\"vi no Instagram\", \"quem me indicou foi...\")",
                  "{n} pessoas chegaram por indicação. Quer que eu te avise na hora? É cliente quente e vale atenção pessoal.",
                  "Quando o paciente disser que veio por indicação ou referência, siga atendendo e inclua "
                  "[AVISAR: chegou por indicação]."),
}


def bloco_prompt(slug: str) -> list:
    est = CL.R.hgetall(CL.K(slug, "oport_estado"))
    p = ["", "=== OPORTUNIDADES (só anotar, não muda o atendimento) ===",
         "Se perceber um destes sinais na conversa, inclua no fim da mensagem, numa linha separada, "
         "[OPORTUNIDADE: chave | detalhe em poucas palavras]. Essa linha não aparece para o paciente. Uma por conversa basta."]
    p += [f"- {k}: {v[0]}" for k, v in GATILHOS.items()]
    aceitas = [GATILHOS[k][2] for k, v in est.items() if v == "aceita" and k in GATILHOS and GATILHOS[k][2]]
    if aceitas:
        p += ["", "=== REGRAS QUE O DONO ACEITOU ==="] + [f"- {x}" for x in aceitas]
        p.append("[AVISAR: ...] manda um aviso para a equipe sem pausar a conversa; a linha não aparece para o paciente.")
    return p


def registrar(slug: str, tel: str, bruto: str):
    for m in RE_OPORT.finditer(bruto or ""):
        partes = [x.strip() for x in m.group(1).split("|")]
        chave = partes[0].lower().replace(" ", "_")
        if chave in GATILHOS:
            CL.R.zadd(CL.K(slug, "oport", chave), {tel: CL.agora().timestamp()})
            if len(partes) > 1 and partes[1]:
                CL.R.hset(CL.K(slug, "oport_detalhe"), chave, partes[1][:120])


def avisos(bruto: str) -> list:
    return [m.group(1).strip() for m in RE_AVISAR.finditer(bruto or "") if m.group(1).strip()]


def limpar(texto: str) -> str:
    return RE_AVISAR.sub("", RE_OPORT.sub("", texto)).strip()


def sugestao_da_semana(slug: str, fim) -> str:
    """Uma sugestão para o resumo (a do gatilho com mais casos). Só depois de uma semana de observação."""
    est = CL.R.hgetall(CL.K(slug, "oport_estado"))
    ini = fim - timedelta(days=7)
    melhor, n_melhor = None, 0
    for k in GATILHOS:
        if est.get(k):
            continue
        primeiro = CL.R.zrange(CL.K(slug, "oport", k), 0, 0, withscores=True)
        if not primeiro or primeiro[0][1] > ini.timestamp():
            continue                        # primeira semana do gatilho: so observa
        n = CL.R.zcount(CL.K(slug, "oport", k), ini.timestamp(), fim.timestamp())
        if n > n_melhor:
            melhor, n_melhor = k, n
    if not melhor:
        return ""
    detalhe = CL.R.hget(CL.K(slug, "oport_detalhe"), melhor) or "vários"
    txt = GATILHOS[melhor][1].format(n=n_melhor, detalhe=detalhe)
    if GATILHOS[melhor][2]:
        CL.R.set(CL.K(slug, "oport_pergunta"), melhor, ex=7 * 86400)
        txt += " Responda SIM ou NÃO."
    else:
        CL.R.hset(CL.K(slug, "oport_estado"), melhor, "informada")
    return txt


async def responder(c: dict, texto: str) -> bool:
    """Resposta do dono à sugestão do resumo. True se era isso."""
    slug = c["slug"]
    chave = CL.R.get(CL.K(slug, "oport_pergunta"))
    if not chave:
        return False
    from dono import eh_sim, _norm
    t = _norm(texto)
    if eh_sim(texto):
        CL.R.hset(CL.K(slug, "oport_estado"), chave, "aceita")
        msg = "Combinado, a partir de agora já faço assim."
    elif t.startswith("nao") or t in ("n", "agora nao"):
        CL.R.hset(CL.K(slug, "oport_estado"), chave, "recusada")
        msg = "Tudo bem, sigo como está."
    else:
        return False
    CL.R.delete(CL.K(slug, "oport_pergunta"))
    import biblioteca as BIB
    await CL.enviar_dono(c, BIB.tel_responsavel(c), msg)
    return True
