"""
Conversa com o dono pelo WhatsApp (handoff do Francisco: "Ativação: 7 confirmações pelo WhatsApp").

O dono é o número cadastrado como "WhatsApp da recepção" (recepcao_tel). Quem pergunta e avisa é a AGA, pelo número
de vendas (CL.enviar_dono), e as respostas dele chegam por lá (mensagem_no_numero_da_aga). Se ele escrever para o
número da clínica, a mensagem também vem para cá, em vez de ser tratada como paciente.

- Ativação: 7 perguntas, uma por vez, com os temas fixos. A pergunta de cada tema vem do nicho
  (campo "perguntas_ativacao", uma por linha); sem isso, usa PERGUNTAS_PADRAO. Endereço e horários,
  quando a gente já conhece (captação, conversa de vendas, ficha), vão como sugestão para só confirmar.
  Preço, condição e pagamento nunca são sugeridos. Não se cita a fonte.
- Fora da ativação: "a consulta agora é R$ 180" atualiza a ficha (a IA só aponta o campo e o valor).

- Depois da 7ª resposta o assistente liga sozinho, se o WhatsApp está conectado (_ligar_assistente). A pergunta
  opcional dos números que ele nunca atende (etapa 8) não segura nada: a resposta vale quando chegar.
- Sem resposta para a opcional: um lembrete depois de 30 min e, 30 min depois dele, o aviso de que a gente já assume
  (cobrar_opcional, chamada pelas rotinas). Depois disso, os números que o dono mandar continuam entrando na lista.

Estado: cl:{slug}:ativacao (hash: etapa 1..8, inicio, fim, sugestao, opcional_em, lembrete_em, sem_resposta).
"""
import re
import unicodedata

import clinicas as CL
import nichos as NI

# (campo da ficha, tema, pergunta padrao, pode sugerir?)
TEMAS = [
    ("responsavel", "Quem responde o que a gente não souber",
     "Quando um paciente perguntar algo que a gente ainda não sabe responder, para quem eu pergunto? "
     "Pode ser você mesmo ou outro número.", False),
    ("endereco", "Onde o cliente encontra o negócio", "Qual é o endereço da clínica?", True),
    ("funcionamento", "Horários", "Quais são os horários de atendimento?", True),
    ("primeiro_preco", "O primeiro preço que todo mundo pergunta",
     "Quanto custa a consulta ou avaliação? É a pergunta que mais chega.", False),
    ("condicao", "A condição que todo cliente precisa saber antes de fechar",
     "Vocês atendem convênio? Se sim, quais?", False),
    ("pagamento", "Formas de pagamento", "Quais formas de pagamento vocês aceitam?", False),
    ("encaixe_regra", "Quando pode encaixar paciente no mesmo dia",
     "Paciente com dor pode ser encaixado no mesmo dia, se houver horário livre?", False),
]
CAMPOS_FICHA = {t[0]: t[1] for t in TEMAS} | {"convenios": "Convênios aceitos", "emoji": "Usar emoji (sim ou não)",
                                             "proximo_passo": "Como o paciente marca"}
ENCAIXE_SIM = "Paciente com dor pode ser encaixado no mesmo dia, se houver horário livre."

_SIM = re.compile(r"^(sim|s|isso|isso mesmo|certo|correto|ok|okay|pode|pode ser|confirmo|confirmado|exato|esta certo|ta certo|"
                  r"perfeito|isso ai|ta|beleza|positivo)[.! ]*$")


PERGUNTA_NUNCA = ("Última, e é opcional: tem algum número que eu nunca devo atender? Família, amigos, pacientes antigos. "
                  "Me manda a lista, um por linha. Se não tiver, responde NÃO.")
FIM_ATIVACAO = ("Pronto, anotei tudo. A partir de agora a gente assume o WhatsApp da clínica. "
                "Se algo mudar, é só me mandar aqui, por exemplo: \"a consulta agora é R$ 180\".")
# do Francisco (29/12), para quem não responde à pergunta opcional
LEMBRETE_NUNCA = ("Só falta uma coisa: tem algum número que eu nunca devo atender, como família? "
                  "Se não tiver, é só responder 'não'.")
FIM_SEM_RESPOSTA = ("Pronto, a partir de agora a gente assume. Se lembrar de algum número que eu nunca devo atender, "
                    "é só me mandar aqui.")
ESPERA_OPCIONAL_MIN = 30


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower().strip()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", t)).strip()


_PRIMEIRA_SIM = {"sim", "s", "isso", "certo", "correto", "ok", "okay", "pode", "confirmo", "exato", "perfeito", "beleza",
                 "positivo", "claro", "ta", "esta", "com", "fechado", "combinado"}


def eh_sim(texto: str) -> bool:
    """'sim', 'isso mesmo', 'sim, pode', 'pode sim', 'claro'... (curto, sem 'nao')."""
    t = _norm(texto)
    if _SIM.match(t):
        return True
    w = t.split()
    return bool(w) and len(w) <= 5 and w[0] in _PRIMEIRA_SIM and "nao" not in w and (
        w[0] not in ("ta", "esta", "com") or (len(w) > 1 and w[1] in ("certo", "certeza", "bom", "otimo")))


def eh_dono(c: dict, tel: str) -> bool:
    if not tel:
        return False
    donos = {CL.tel_br(x) for x in (c.get("recepcao_tel", ""), c.get("responsavel_tel", "")) if CL.so_digitos(x)}
    return CL.tel_br(tel) in donos


def _chave(slug: str) -> str:
    return CL.K(slug, "ativacao")


def estado(slug: str) -> dict:
    return CL.R.hgetall(_chave(slug))


def em_ativacao(slug: str) -> bool:
    """Ainda faltam respostas das 7."""
    e = estado(slug)
    return 1 <= int(e.get("etapa") or 0) <= len(TEMAS) and not e.get("fim")


def _falta_a_opcional(slug: str) -> bool:
    e = estado(slug)
    return int(e.get("etapa") or 0) == len(TEMAS) + 1 and not e.get("fim")


def _por_linha(texto: str) -> str:
    """"mãe 51 98888-7777, pai 51 97777-6666" -> um número por linha."""
    return re.sub(r"\s*[,;]\s*", "\n", texto or "")


def _so_numeros(texto: str) -> bool:
    """Lista de números, com no máximo um nome curto em cada linha ("Mãe 51 98888-7777")."""
    linhas = [x for x in _por_linha(texto).splitlines() if x.strip()]
    return bool(linhas) and all(CL.tel_br(x) and len(re.findall(r"[a-z]+", _norm(x))) <= 3 for x in linhas)


def _responde_a_opcional(slug: str, texto: str) -> bool:
    """O assistente já está atendendo: esta mensagem é a lista de números ou a resposta de outra pergunta?"""
    if any(CL.tel_br(linha) for linha in _por_linha(texto).splitlines()):
        return True
    return not _espera_resposta(slug) and _disse_nao(texto)


def _disse_nao(texto: str) -> bool:
    return bool(re.match(r"^(nao|n|nenhum|nenhuma|ninguem)\b", _norm(texto)))


async def cobrar_opcional(agora):
    """Pergunta opcional sem resposta: lembra uma vez e, se continuar assim, avisa que a gente já assumiu."""
    for c in CL.listar_clinicas():
        slug = c["slug"]
        e = estado(slug)
        if not _falta_a_opcional(slug) or not e.get("opcional_em") or c.get("desativada") or CL.situacao(c) != "ativa":
            continue
        try:
            passou = (agora - CL.datetime.fromisoformat(e.get("lembrete_em") or e["opcional_em"])).total_seconds()
            if passou < ESPERA_OPCIONAL_MIN * 60:
                continue
            dono = CL.tel_br(c["recepcao_tel"])
            if not e.get("lembrete_em"):
                CL.R.hset(_chave(slug), mapping={"lembrete_em": agora.isoformat(timespec="seconds")})
                if not await CL.enviar_dono(c, dono, LEMBRETE_NUNCA):
                    CL.R.hdel(_chave(slug), "lembrete_em")          # tenta na próxima rodada
                continue
            # "a partir de agora a gente assume" só sai se for verdade
            if not c.get("bot_ativo") or (await CL.status_conexao(c))["estado"] != "conectado" or not _falta_a_opcional(slug):
                continue
            CL.R.hset(_chave(slug), mapping={"fim": agora.isoformat(timespec="seconds"), "sem_resposta": "1"})
            if not await CL.enviar_dono(c, dono, FIM_SEM_RESPOSTA):
                CL.R.hdel(_chave(slug), "fim", "sem_resposta")
        except Exception as ex:
            print(f"CLINICA {slug} pergunta opcional: {ex}")


async def _depois_do_aviso(c: dict, texto: str) -> bool:
    """Ativação encerrada: "se lembrar de algum número que eu nunca devo atender, é só me mandar aqui"."""
    slug = c["slug"]
    if _so_numeros(texto):
        import contatos as CT
        CT.adicionar_nunca(slug, _por_linha(texto))
        CL.R.hdel(_chave(slug), "sem_resposta")
        n = sum(1 for x in _por_linha(texto).splitlines() if x.strip())
        await CL.enviar_dono(c, CL.tel_br(c["recepcao_tel"]), _anotei(n).strip())
        return True
    if estado(slug).get("sem_resposta") and not _espera_resposta(slug) and _disse_nao(texto) and len(_norm(texto).split()) <= 3:
        CL.R.hdel(_chave(slug), "sem_resposta")         # o "não" atrasado da pergunta opcional: nada a fazer
        return True
    return False


def _anotei(n: int) -> str:
    return f"Anotei {n} número{'s' if n != 1 else ''}: com eles eu não falo. " if n else ""


async def _ligar_assistente(slug: str):
    """Liga o assistente depois das 7 respostas, com o WhatsApp conectado. Só uma vez: se alguém já ligou ou desligou
    no painel, vale o que a pessoa escolheu."""
    c = CL.obter_clinica(slug)
    if not c or c.get("bot_ativo") or c.get("ja_ligou") or c.get("desativada") or CL.situacao(c) != "ativa":
        return
    if not c.get("conectado_em") and (await CL.status_conexao(c))["estado"] != "conectado":
        return                      # quando conectar, evento_conexao chama de novo
    c = CL.obter_clinica(slug)
    c["bot_ativo"] = c["ja_ligou"] = True
    CL.salvar_clinica(c)
    print(f"CLINICA {slug}: assistente ligado no fim da ativação")


async def ao_conectar(c: dict):
    """Primeira conexão do WhatsApp da clínica: começa as 7 perguntas ou, se já foram respondidas, liga o assistente."""
    e = estado(c["slug"])
    if not e.get("etapa"):
        await iniciar(c)
    elif not em_ativacao(c["slug"]):
        await _ligar_assistente(c["slug"])


def perguntas(c: dict) -> list:
    linhas = [x.strip(" -•\t") for x in (NI.nicho_da_clinica(c).get("perguntas_ativacao") or "").splitlines() if x.strip()]
    return [linhas[i] if i < len(linhas) else TEMAS[i][2] for i in range(len(TEMAS))]


def _conhecido(c: dict, campo: str) -> str:
    """O que a gente já sabe do negócio (ficha, captação ou conversa de vendas)."""
    v = (CL.obter_conf(c["slug"]).get(campo) or "").strip()
    if v:
        return v
    try:
        lead = CL.dados_do_lead(CL.tel_br(c.get("lead_tel") or c.get("recepcao_tel", "")))
    except Exception:
        lead = {}
    return (lead.get({"funcionamento": "horario"}.get(campo, campo)) or "").strip()


def texto_pergunta(c: dict, etapa: int) -> tuple[str, str]:
    campo, _, _, sugere = TEMAS[etapa - 1]
    p = perguntas(c)[etapa - 1]
    sug = _conhecido(c, campo) if sugere else ""
    txt = f"{etapa}/7. {p}"
    if sug:
        txt = f"{etapa}/7. Do que a gente conhece do seu negócio: {sug}. Está certo? Se não, me manda o certo."
    return txt, sug


async def iniciar(c: dict) -> bool:
    if not CL.so_digitos(c.get("recepcao_tel", "")):
        return False
    slug = c["slug"]
    CL.R.delete(_chave(slug))
    txt, sug = texto_pergunta(c, 1)
    CL.R.hset(_chave(slug), mapping={"etapa": 1, "inicio": CL.agora().isoformat(timespec="seconds"), "sugestao": sug})
    await CL.enviar_dono(c, CL.tel_br(c["recepcao_tel"]),
                    "Oi! Para eu começar a atender os seus pacientes, preciso confirmar 7 coisas com você. "
                    "Leva uns 10 minutos, e o resto eu aprendo no dia a dia.")
    await CL.enviar_dono(c, CL.tel_br(c["recepcao_tel"]), txt)
    return True


def _guardar(c: dict, campo: str, valor: str):
    slug = c["slug"]
    conf = CL.obter_conf(slug)
    if campo == "encaixe_regra":                       # 7a pergunta: "não" = sem encaixe; "sim" vira a regra por extenso
        if re.match(r"^(nao|não|n)\b", valor.strip().lower()):
            valor = ""
        elif eh_sim(valor):
            valor = ENCAIXE_SIM
    conf[campo] = valor.strip()[:2000]
    if campo == "condicao" and not conf.get("convenios") and not re.match(r"^(nao|não)\b", valor.strip().lower()):
        conf["convenios"] = valor.strip()[:2000]
    conf["atualizado_em"] = CL.agora().isoformat(timespec="seconds")
    conf["atualizado_por"] = "WhatsApp do dono"
    CL.salvar_conf(slug, conf)
    if campo == "responsavel":
        tel = CL.so_digitos(valor)
        if len(tel) >= 10:
            c = CL.obter_clinica(slug)
            c["responsavel_tel"] = tel
            CL.salvar_clinica(c)


async def responder_ativacao(c: dict, texto: str):
    slug = c["slug"]
    e = estado(slug)
    etapa = int(e.get("etapa") or 0)
    dono = CL.tel_br(c["recepcao_tel"])
    if etapa == len(TEMAS) + 1:                       # passo opcional: números que o assistente nunca atende
        import contatos as CT
        n = 0 if re.match(r"^(nao|não|n|nenhum|nenhuma|ninguem|ninguém)\b", texto.strip().lower()) else CT.adicionar_nunca(slug, _por_linha(texto))
        CL.R.hset(_chave(slug), mapping={"fim": CL.agora().isoformat(timespec="seconds")})
        await CL.enviar_dono(c, dono, _anotei(n) + FIM_ATIVACAO)
        return
    if not 1 <= etapa <= len(TEMAS):
        return
    campo = TEMAS[etapa - 1][0]
    sug = e.get("sugestao") or ""
    _guardar(c, campo, sug if (sug and eh_sim(texto)) else texto)
    if etapa == len(TEMAS):
        CL.R.hset(_chave(slug), mapping={"etapa": etapa + 1, "sugestao": "",
                                                 "opcional_em": CL.agora().isoformat(timespec="seconds")})
        await _ligar_assistente(slug)
        await CL.enviar_dono(c, dono, PERGUNTA_NUNCA)
        return
    txt, sug = texto_pergunta(c, etapa + 1)
    CL.R.hset(_chave(slug), mapping={"etapa": etapa + 1, "sugestao": sug})
    await CL.enviar_dono(c, dono, txt)


def _pedido_ficha(texto: str, conf: dict) -> str:
    campos = "\n".join(f"- {k}: {v} (hoje: {conf.get(k) or 'vazio'})" for k, v in CAMPOS_FICHA.items())
    return ("O dono de um negócio mandou esta mensagem para o atendimento digital dele:\n"
            f"\"{texto[:600]}\"\n\nCampos da ficha do negócio:\n{campos}\n\n"
            "Se a mensagem pede para mudar um desses campos, responda só com JSON "
            "{\"campo\": \"<nome>\", \"valor\": \"<valor novo completo do campo>\"}. "
            "Para emoji, valor \"sim\" ou \"nao\". Se não pede mudança de ficha, responda {\"campo\": null}.")


async def atualizar_ficha(c: dict, texto: str) -> str | None:
    """Mensagem do dono fora da ativação. Devolve o texto de confirmação ou None se não era mudança de ficha."""
    slug = c["slug"]
    conf = CL.obter_conf(slug)
    try:
        import asyncio
        v = await asyncio.to_thread(CL._ia_aux, _pedido_ficha(texto, conf),
                                    CL.K(slug, "tokens", CL.agora().strftime("%Y-%m")), 200)
    except Exception as e:
        print(f"CLINICA {slug} ficha por mensagem: {e}")
        return None
    campo, valor = (v or {}).get("campo"), str((v or {}).get("valor") or "").strip()
    if campo not in CAMPOS_FICHA or not valor:
        return None
    if campo == "emoji":
        valor = "1" if _norm(valor).startswith("s") else ""
        _guardar(c, "emoji", valor)
        return "Combinado: " + ("posso usar emoji nas mensagens." if valor else "sem emoji nas mensagens.")
    _guardar(c, campo, valor)
    return f"Anotado. {CAMPOS_FICHA[campo]}: {valor}"


async def mensagem_do_dono(c: dict, texto: str) -> bool:
    """Trata a mensagem do dono. True se tratou (não vira conversa de paciente)."""
    if em_ativacao(c["slug"]):
        await responder_ativacao(c, texto)
        return True
    opcional = _falta_a_opcional(c["slug"])
    if opcional and _responde_a_opcional(c["slug"], texto):
        await responder_ativacao(c, texto)
        return True
    if not opcional and await _depois_do_aviso(c, texto):
        return True
    import biblioteca as BIB
    import oportunidades as OP
    if await OP.responder(c, texto):
        return True
    if await BIB.responder_aprovacao(c, texto) or await BIB.responder_duvida(c, texto):
        return True
    ok = await atualizar_ficha(c, texto)
    if ok:
        await CL.enviar_dono(c, CL.tel_br(c["recepcao_tel"]), ok)
        return True
    if opcional and not texto.strip().endswith("?"):      # "minha mãe e meu irmão": sem número, encerra a pergunta
        await responder_ativacao(c, texto)
        return True
    return False


def clinica_do_dono(tel: str) -> dict | None:
    """A clínica ativa deste dono. Com mais de uma, a que está em ativação; depois, a que espera resposta dele."""
    minhas = [c for c in CL.listar_clinicas() if not c.get("desativada") and CL.situacao(c) == "ativa" and eh_dono(c, tel)]
    minhas.sort(key=lambda c: (not em_ativacao(c["slug"]), not _espera_resposta(c["slug"])))
    return minhas[0] if minhas else None


def _espera_resposta(slug: str) -> bool:
    return bool(CL.R.exists(CL.K(slug, "aprovar")) or CL.R.exists(CL.K(slug, "oport_pergunta"))
                or CL.R.llen(CL.K(slug, "duvidas_fila")))


async def mensagem_no_numero_da_aga(tel: str, texto: str) -> bool:
    """Mensagem que chegou no número de vendas. True se era do dono de uma clínica ativa e foi tratada aqui."""
    c = clinica_do_dono(tel)
    if not c:
        return False
    if not em_ativacao(c["slug"]) and texto.strip().endswith("?"):
        return False                # pergunta para a AGA: nunca vira resposta para um paciente
    return await mensagem_do_dono(c, texto)
