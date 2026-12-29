"""
Quais conversas o assistente assume (handoff do Francisco: "Regras de negócio do atendimento").

- Assume quem nunca falou direto com o dono, ou não fala com ele há mais de 6 meses (DIAS_DONO).
  "Falar direto" = mensagem enviada pelo celular da clínica, e não pelo assistente.
  Guardamos a data da última (campo ultimo_dono_em da conversa). Para contato novo, perguntamos à
  Evolution se há mensagem do dono no histórico do WhatsApp (best-effort: se falhar, segue a regra com
  o que temos).
- Conversa pessoal: na primeira mensagem de um contato, se for claramente pessoal, o assistente não
  responde, avisa o dono e marca o contato como excluído para sempre. Um "oi" sozinho não é pessoal.
- Excluído (campo excluido da conversa): o assistente nunca responde. Dá para desfazer no painel.
- Lista "nunca atender" (ficha da clínica, campo nunca_atender): números que a clínica cadastra antes,
  em Configurações ou no passo opcional da ativação (família, amigos, pacientes antigos).
"""
import asyncio
import re
from datetime import datetime, timedelta

import clinicas as CL

DIAS_DONO = 180
_SO_SAUDACAO = re.compile(r"^(oi+|ola|olá|bom dia|boa tarde|boa noite|e ai|eai|opa|alo|alô|hello|hi)[\s!.,?]*$", re.I)


def _dt(iso: str):
    try:
        d = datetime.fromisoformat(iso)
        return d.replace(tzinfo=None) if d.tzinfo else d
    except (TypeError, ValueError):
        return None


def registrar_dono(slug: str, tel: str, quando: str | None = None):
    CL.R.hset(CL.K(slug, "conv", tel), "ultimo_dono_em", quando or CL.agora().isoformat(timespec="seconds"))


def dono_recente(info: dict) -> bool:
    d = _dt(info.get("ultimo_dono_em", ""))
    if not d:
        return False
    agora = CL.agora()
    agora = agora.replace(tzinfo=None) if agora.tzinfo else agora
    return agora - d < timedelta(days=DIAS_DONO)


def excluir(slug: str, tel: str, motivo: str):
    CL.R.hset(CL.K(slug, "conv", tel), mapping={"excluido": "1", "excluido_motivo": motivo[:200],
                                                 "excluido_em": CL.agora().isoformat(timespec="seconds")})


def lista_nunca(conf: dict) -> set:
    """Números que a clínica cadastrou para o assistente nunca atender (um por linha, com ou sem nome)."""
    out = set()
    for linha in (conf.get("nunca_atender") or "").splitlines():
        t = CL.tel_br(linha)
        if t:
            out.update(CL.variantes_tel(t))
    return out


def adicionar_nunca(slug: str, texto: str) -> int:
    """Junta à lista os números que aparecem no texto (um por linha). Devolve quantos números novos."""
    conf = CL.obter_conf(slug)
    antes = lista_nunca(conf)
    novas = [l.strip() for l in (texto or "").splitlines() if CL.tel_br(l) and CL.tel_br(l) not in antes]
    if novas:
        conf["nunca_atender"] = "\n".join(x for x in [(conf.get("nunca_atender") or "").strip()] + novas if x)
        CL.salvar_conf(slug, conf)
    return len(novas)


def incluir(slug: str, tel: str):
    CL.R.hdel(CL.K(slug, "conv", tel), "excluido", "excluido_motivo", "excluido_em")


async def historico_do_dono_evolution(c: dict, tel: str) -> str | None:
    """Data (iso) da última mensagem que o dono mandou para este contato antes de conectar, pela Evolution."""
    if not CL.evo_configurada(c):
        return None
    regs, respondeu = [], False
    for numero in CL.variantes_tel(CL.tel_envio(tel)):      # o WhatsApp guarda o contato com ou sem o 9 extra
        try:
            code, d = await CL._evo("POST", f"/chat/findMessages/{c['evo_instance']}",
                                    {"where": {"key": {"remoteJid": f"{numero}@s.whatsapp.net", "fromMe": True}},
                                     "limit": 20}, timeout=15)
        except Exception as e:
            print(f"CLINICA {c['slug']} historico do dono: {e}")
            continue
        if code >= 300:
            continue
        respondeu = True
        msgs = d.get("messages", d)
        regs += (msgs.get("records", []) if isinstance(msgs, dict) else (msgs if isinstance(msgs, list) else d.get("lista", []))) or []
    if not respondeu:
        return None
    marcas = []
    for m in regs or []:
        if not isinstance(m, dict):
            continue
        if CL.R.get(CL.K(c["slug"], "evo_enviada", str((m.get("key") or {}).get("id", "")))):
            continue      # enviada pelo assistente
        try:
            marcas.append(int(m.get("messageTimestamp") or 0))
        except (TypeError, ValueError):
            pass
    if not marcas or not max(marcas):
        return None
    return datetime.fromtimestamp(max(marcas), CL.agora().tzinfo).isoformat(timespec="seconds")


async def pode_assumir(c: dict, tel: str) -> bool:
    """Regra dos 6 meses e excluídos. Atualiza o estado da conversa quando ela é do dono."""
    slug = c["slug"]
    info = CL.conv(slug, tel)
    if info.get("excluido"):
        return False
    if CL.tel_br(tel) in lista_nunca(CL.obter_conf(slug)):
        return False
    if "dono_checado" not in info:
        CL.R.hset(CL.K(slug, "conv", tel), "dono_checado", "1")
        if not info.get("ultimo_dono_em"):
            quando = await historico_do_dono_evolution(c, tel)
            if quando:
                registrar_dono(slug, tel, quando)
                info = CL.conv(slug, tel)
    if dono_recente(info):
        if info["estado"] == "assistente":
            CL.R.hset(CL.K(slug, "conv", tel), mapping={"estado": "humano", "assumido_por": "conversa do dono"})
        return False
    if info["estado"] == "humano" and info.get("assumido_por") in ("celular da clínica", "conversa do dono"):
        CL.devolver(slug, tel)          # o dono não fala com ele há mais de 6 meses: volta para o assistente
    return True


def _pedido_pessoal(msgs: list) -> str:
    txt = "\n".join(m["texto"] for m in msgs if m["papel"] == "paciente")[-1200:]
    return ("Um negócio recebeu esta primeira mensagem no WhatsApp:\n\"" + txt + "\"\n\n"
            "Ela é CLARAMENTE uma conversa pessoal com o dono (família, amigo, namoro, assunto íntimo), "
            "e não algo sobre o negócio? Saudação sozinha, pergunta de serviço, preço, horário ou qualquer dúvida "
            "NÃO é pessoal. Na dúvida, NÃO é pessoal. Responda só JSON {\"pessoal\": true} ou {\"pessoal\": false}.")


async def eh_conversa_pessoal(c: dict, tel: str) -> bool:
    """Só na primeira mensagem do contato (o assistente ainda não respondeu)."""
    slug = c["slug"]
    msgs = CL.historico(slug, tel)
    if any(m["papel"] != "paciente" for m in msgs):
        return False
    pac = [m for m in msgs if m["papel"] == "paciente"]
    if not pac or all(_SO_SAUDACAO.match(m["texto"].strip()) for m in pac):
        return False
    try:
        v = await asyncio.to_thread(CL._ia_aux, _pedido_pessoal(msgs),
                                    CL.K(slug, "tokens", CL.agora().strftime("%Y-%m")), 30)
    except Exception as e:
        print(f"CLINICA {slug} conversa pessoal: {e}")
        return False
    return (v or {}).get("pessoal") is True


async def tratar_pessoal(c: dict, tel: str, nome: str):
    excluir(c["slug"], tel, "conversa pessoal")
    quem = nome or CL.fmt_tel(tel)
    import biblioteca as BIB
    if BIB.tel_responsavel(c):
        await CL.enviar_dono(c, BIB.tel_responsavel(c), f"Chegou uma conversa pessoal de {quem}, deixei com você.")
