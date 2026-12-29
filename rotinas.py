"""
Rotinas agendadas das clínicas (handoff do Francisco: "Resumo semanal, oportunidades e retomada").

- Resumo de sábado ao meio-dia e mensagem de segunda de manhã, para o WhatsApp do dono.
- Retomada do cliente final que parou antes do próximo passo: 2 horas depois, depois a manhã seguinte,
  e então a conversa conta como "parou no meio" no resumo. Sempre em horário comercial, no máximo uma por dia.

Roda a cada RODADA_SEG (main.py liga o loop). Cada envio tem uma marca no Redis para não repetir.
"""
import asyncio
import json
from datetime import date, datetime, timedelta

import agenda as AG
import clinicas as CL
import nichos as NI

RODADA_SEG = 300
HORA_RESUMO = 12          # sábado
HORA_SEGUNDA = 8
RETOMADA_1_H = 2
PESO_NO_HORARIO, PESO_FORA = 3, 4
PADRAO_SEMANA = {d: [(8 * 60, 18 * 60)] for d in range(5)}     # sem agenda cadastrada: seg a sex 8h-18h


# ---------- horario de funcionamento ----------
def horario_semana(conf: dict) -> dict:
    """{dia_semana: [(ini, fim)]} juntando os horários de todos os profissionais com agenda."""
    out = {}
    for d in range(7):
        ints = sorted(i for p in AG.profs_com_agenda(conf) for i in AG.intervalos_do_dia(p, d))
        juntos = []
        for a, b in ints:
            if juntos and a <= juntos[-1][1]:
                juntos[-1] = (juntos[-1][0], max(juntos[-1][1], b))
            else:
                juntos.append((a, b))
        if juntos:
            out[d] = juntos
    return out or dict(PADRAO_SEMANA)


def no_horario(conf: dict, quando: datetime, semana: dict | None = None) -> bool:
    semana = semana if semana is not None else horario_semana(conf)
    t = quando.hour * 60 + quando.minute
    return any(a <= t < b for a, b in semana.get(quando.weekday(), []))


def horas_funcionamento(semana: dict) -> float:
    return sum(b - a for ints in semana.values() for a, b in ints) / 60


# ---------- resumo semanal ----------
def _dt(iso: str):
    try:
        d = datetime.fromisoformat(iso)
        return d.astimezone(CL.BR) if d.tzinfo else d.replace(tzinfo=CL.BR)
    except (TypeError, ValueError):
        return None


def numeros_da_semana(slug: str, conf: dict, fim: datetime) -> dict:
    ini = fim - timedelta(days=7)
    semana = horario_semana(conf)
    no_h = fora = 0
    for tel in CL.R.zrangebyscore(CL.K(slug, "convs"), ini.timestamp(), "+inf"):
        info = CL.conv(slug, tel)
        primeira = _dt(info.get("primeira_em", ""))
        if not primeira or not ini <= primeira < fim or info.get("excluido"):
            continue
        if info.get("assumido_por") == "conversa do dono":
            continue                       # conversa do dono: a gente nao assumiu
        if no_horario(conf, primeira, semana):
            no_h += 1
        else:
            fora += 1
    h_func = horas_funcionamento(semana)
    passos = 0
    for i in range(7):
        h = CL.R.hgetall(CL.K(slug, "stats", (fim - timedelta(days=i + 1)).strftime("%Y-%m-%d")))
        passos += int(h.get("agendamentos", 0))
    parou = CL.R.zcount(CL.K(slug, "parou_no_meio"), ini.timestamp(), fim.timestamp())
    return {"no_horario": no_h, "fora": fora, "preocupacoes": no_h * PESO_NO_HORARIO + fora * PESO_FORA,
            "horas": round((168 - h_func) + 0.2 * h_func), "passos": passos, "parou": parou}


def texto_resumo(c: dict, n: dict) -> str:
    nicho = NI.nicho_da_clinica(c)
    frase = (nicho.get("frase_resultado") or "E {n} novos já estão na sua agenda.").replace("{n}", str(n["passos"]))
    perdidos = "Contatos perdidos: 0." if not n["parou"] else f"Conversas que pararam no meio: {n['parou']}."
    return ("Oi! A sua semana com a AGA:\n\n"
            f"A gente estima que você deixou de se preocupar {n['preocupacoes']} vezes com o WhatsApp do seu negócio.\n\n"
            f"Foram {n['horas']} horas sem precisar pensar nele: noites, fim de semana e aqueles momentos em que você "
            "simplesmente não podia pegar o celular. Sem se perguntar se o cliente foi atendido ou se precisava responder "
            "naquele momento.\n\n"
            + (f"{frase} " if n["passos"] else "") + perdidos + "\n\n"
            + NI.ASSINATURA)


def texto_segunda(c: dict, chegou_alguem: bool) -> str:
    t = (f"Bom dia! Mais uma semana começando, e o WhatsApp da {c.get('nome', 'clínica')} continua com a gente. "
         "Pode focar no seu trabalho")
    return t + (" e em quem chegou semana passada." if chegou_alguem else ".")


def _dono(c: dict) -> str:
    return CL.tel_br(c.get("recepcao_tel", "")) if CL.so_digitos(c.get("recepcao_tel", "")) else ""


def _ativa(c: dict) -> bool:
    return bool(c.get("bot_ativo")) and not c.get("desativada") and CL.situacao(c) == "ativa"


async def resumos(agora: datetime):
    sabado = agora.weekday() == 5 and agora.hour >= HORA_RESUMO
    segunda = agora.weekday() == 0 and HORA_SEGUNDA <= agora.hour < 12
    if not (sabado or segunda):
        return
    marca = "resumo" if sabado else "segunda"
    for c in CL.listar_clinicas():
        if not _ativa(c) or not _dono(c):
            continue
        k = CL.K(c["slug"], "rotina", marca, agora.strftime("%Y-%m-%d"))
        if not CL.R.set(k, "1", nx=True, ex=3 * 86400):
            continue
        conf = CL.obter_conf(c["slug"])
        try:
            if sabado:
                await CL.enviar_dono(c, _dono(c), texto_resumo(c, numeros_da_semana(c["slug"], conf, agora)))
                import oportunidades as OP
                sug = OP.sugestao_da_semana(c["slug"], agora)
                if sug:
                    await CL.enviar_dono(c, _dono(c), sug)
            else:
                n = numeros_da_semana(c["slug"], conf, agora - timedelta(days=2))
                await CL.enviar_dono(c, _dono(c), texto_segunda(c, (n["no_horario"] + n["fora"]) > 0))
        except Exception as e:
            print(f"ROTINA {c['slug']} {marca}: {e}")


# ---------- retomada do cliente final ----------
def _ultima(slug: str, tel: str, papel: str):
    for m in reversed(CL.historico(slug, tel)):
        if m["papel"] == papel:
            return m
    return None


def _ja_tem_proximo_passo(slug: str, tel: str) -> bool:
    if AG.consultas_do_tel(slug, tel):
        return True
    return any(p.get("tel") == tel and p.get("status") == "novo" for p in CL.listar_pedidos(slug, 50))


def _esperando_duvida(slug: str, tel: str) -> bool:
    import biblioteca as BIB
    return any(d["tel"] == tel for d in BIB.esperando(slug))


def _texto_retomada(c: dict, tel: str, etapa: int) -> str:
    nome = (CL.conv(c["slug"], tel).get("nome") or "").split(" ")[0]
    conversa = "\n".join(("Paciente: " if m["papel"] == "paciente" else "Clínica: ") + m["texto"]
                          for m in CL.historico(c["slug"], tel)[-12:])
    modelo = ("Oi, {nome}! Ainda posso te ajudar com {assunto}? {próximo passo}" if etapa == 1 else
              "{nome}, só pra não deixar sua dúvida sobre {assunto} sem resposta: {resposta curta}. "
              "Se quiser seguir, é só me falar.")
    try:
        v = CL._ia_aux(
            f"Conversa de WhatsApp da {c.get('nome', 'clínica')} com um paciente que parou de responder:\n{conversa}\n\n"
            f"Escreva a retomada seguindo este modelo: \"{modelo}\". Nome do paciente: {nome or '(sem nome: comece sem nome)'}. "
            "O assunto é o que ele queria; o próximo passo é marcar o horário. Use só o que está na conversa, sem inventar "
            "preço ou horário, sem pressão, sem culpa, sem desconto, sem emoji, no máximo 3 linhas. "
            "Responda só JSON {\"mensagem\": \"...\"}.", CL.K(c["slug"], "tokens", CL.agora().strftime("%Y-%m")), 250)
        return str((v or {}).get("mensagem") or "").strip()
    except Exception as e:
        print(f"ROTINA {c['slug']} texto retomada: {e}")
        return ""


async def retomadas(agora: datetime):
    for c in CL.listar_clinicas():
        if not _ativa(c):
            continue
        slug = c["slug"]
        conf = CL.obter_conf(slug)
        semana = horario_semana(conf)
        if not no_horario(conf, agora, semana):
            continue
        for tel in CL.R.zrangebyscore(CL.K(slug, "convs"), (agora - timedelta(days=3)).timestamp(), "+inf"):
            try:
                await _retomar(c, conf, tel, agora)
            except Exception as e:
                print(f"ROTINA {slug} retomada {tel}: {e}")


async def _retomar(c: dict, conf: dict, tel: str, agora: datetime):
    slug = c["slug"]
    info = CL.conv(slug, tel)
    if info["estado"] != "assistente" or info.get("excluido") or tel == CL.EXP_TEL:
        return
    hist = CL.historico(slug, tel)
    if not hist or hist[-1]["papel"] != "assistente":
        return
    ult_pac = _ultima(slug, tel, "paciente")
    if not ult_pac:
        return
    rk = CL.K(slug, "retomada", tel)
    r = CL.R.hgetall(rk)
    if r.get("base") != ult_pac["em"]:             # o paciente falou de novo: recomeça
        r = {"base": ult_pac["em"], "etapa": "0"}
        CL.R.delete(rk)
        CL.R.hset(rk, mapping=r)
        CL.R.expire(rk, 10 * 86400)
    etapa = int(r.get("etapa", 0))
    if etapa >= 3:
        return
    ult_ass = _dt(hist[-1]["em"])
    if not ult_ass or _ja_tem_proximo_passo(slug, tel) or _esperando_duvida(slug, tel):
        return
    if r.get("ultima_em") and _dt(r["ultima_em"]).date() == agora.date():
        return                                      # no maximo uma por dia
    if etapa == 0 and agora - ult_ass >= timedelta(hours=RETOMADA_1_H):
        nova = 1
    elif etapa == 1 and agora.date() > _dt(r["ultima_em"]).date() and agora.hour < 12:
        nova = 2
    elif etapa == 2 and agora.date() > _dt(r["ultima_em"]).date():
        CL.R.hset(rk, mapping={"etapa": "3"})
        CL.R.zadd(CL.K(slug, "parou_no_meio"), {tel: agora.timestamp()})
        return
    else:
        return
    txt = await asyncio.to_thread(_texto_retomada, c, tel, nova)
    if not txt:
        return
    CL.R.hset(rk, mapping={"etapa": str(nova), "ultima_em": agora.isoformat(timespec="seconds")})
    CL.registrar_msg(slug, tel, "assistente", txt)
    await CL.enviar(c, tel, txt)


async def alertas_de_limite(agora: datetime):
    """Aviso interno (uma vez por mês e clínica) quando o assistente passa do limite de mensagens do plano."""
    for c in CL.listar_clinicas():
        u = CL.uso_do_mes(c)
        if not u["acima"]:
            continue
        if not CL.R.set(CL.K(c["slug"], "alerta_limite", u["mes"]), "1", nx=True, ex=40 * 86400):
            continue
        await CL.avisar_equipe_aga(
            f"{c.get('nome', c['slug'])} passou do limite de mensagens em {u['mes']}: {u['mensagens']} de {u['limite']}. "
            f"Acima do limite: {u['acima']} (cerca de {CL.fmt_reais(u['excedente_reais'])}).", "Clínica passou do limite")


async def quedas_de_whatsapp(agora: datetime):
    """A cada rodada (5 min) confere o WhatsApp de cada clínica ativa e avisa a equipe quando cai e quando volta.
    'erro' (não deu para consultar) não conta como queda."""
    for c in CL.listar_clinicas():
        if not c.get("bot_ativo") or c.get("desativada") or CL.situacao(c) != "ativa":
            continue
        try:
            st = await CL.status_conexao(c)
        except Exception as e:
            print(f"ROTINA {c['slug']} status: {e}")
            continue
        chave = CL.K(c["slug"], "queda_whatsapp")
        nome = c.get("nome", c["slug"])
        if st["estado"] == "desconectado":
            if CL.R.set(chave, agora.isoformat(timespec="seconds"), nx=True):
                await CL.avisar_equipe_aga(f"O WhatsApp da {nome} caiu: {st.get('detalhe', '')}",
                                           "WhatsApp de clínica caiu")
        elif st["estado"] == "conectado":
            desde = CL.R.get(chave)
            if desde:
                CL.R.delete(chave)
                try:
                    a, d = agora, datetime.fromisoformat(desde)
                    minutos = int(((a.replace(tzinfo=None) if a.tzinfo else a)
                                   - (d.replace(tzinfo=None) if d.tzinfo else d)).total_seconds() // 60)
                except ValueError:
                    minutos = 0
                await CL.avisar_equipe_aga(f"O WhatsApp da {nome} voltou. Ficou fora cerca de {minutos} min.",
                                           "WhatsApp de clínica voltou")


async def rodada():
    agora = CL.agora()
    import dono as DONO
    await DONO.cobrar_opcional(agora)
    await resumos(agora)
    await retomadas(agora)
    await alertas_de_limite(agora)
    await quedas_de_whatsapp(agora)


async def loop():
    while True:
        await asyncio.sleep(RODADA_SEG)
        try:
            await rodada()
        except Exception as e:
            print(f"ROTINA ERRO: {e}")
