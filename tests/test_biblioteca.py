"""Biblioteca de respostas: modelos do nicho, aprovadas no prompt, dúvida pelo WhatsApp e aprovação em 2 passos."""
import asyncio
import json

import pytest

import biblioteca as BIB
import clinicas as CL
import dono as DONO
import nichos as NI
from conftest import SLUG

RESP = "5551999998888"
PAC = "5551988887777"


@pytest.fixture
def clinica(conf, monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "bot_ativo": True, "recepcao_tel": "51999998888", "webhook_chave": "k"}
    CL.salvar_clinica(c)
    env = []

    async def enviar(c_, tel, texto):
        env.append((tel, texto))
        return True
    monkeypatch.setattr(CL, "enviar", enviar)
    return c, env


def rodar(co):
    return asyncio.run(co)


def test_modelos_do_nicho_aceitam_os_dois_formatos():
    n = {"biblioteca": "P: Atendem sábado?\nR: Atendemos sábado de manhã.\n\nTem estacionamento? | Tem, na rua de trás."}
    m = BIB.modelos_do_nicho(n)
    assert [x["pergunta"] for x in m] == ["Atendem sábado?", "Tem estacionamento?"]
    assert m[1]["resposta"] == "Tem, na rua de trás." and m[0]["id"] == "n1"


def test_aprovadas_entram_no_prompt_com_data_e_quem(clinica, conf):
    c, _ = clinica
    BIB.aprovar(SLUG, "Atendem domingo?", "Não, só de segunda a sábado.", "Dra. Ana", "painel")
    it = BIB.aprovadas(SLUG)[0]
    assert it["aprovado_por"] == "Dra. Ana" and it["aprovado_em"]
    p = CL.montar_prompt(c, conf)
    assert "Atendem domingo?" in p and "[DUVIDA:" in p


def test_duvida_com_modelo_sim_e_posso_responder_sempre_assim(clinica, monkeypatch):
    c, env = clinica
    n = NI.obter_nicho("dentistas")
    n["biblioteca"] = "P: Atendem domingo?\nR: Não atendemos aos domingos."
    NI.salvar_nicho(n)

    def ia(pedido, *a, **k):
        return {"item": 1} if "biblioteca" in pedido else {"mensagem": "Confirmei aqui: não atendemos aos domingos."}
    monkeypatch.setattr(CL, "_ia_aux", ia)
    rodar(BIB.registrar_duvida(c, PAC, "Maria", "vocês atendem aos domingos?"))
    assert env[-1][0] == RESP and "Dúvida na conversa com Maria" in env[-1][1] and "Sugestão" in env[-1][1]
    assert rodar(DONO.mensagem_do_dono(c, "sim"))
    assert env[-2] == (PAC, "Confirmei aqui: não atendemos aos domingos.")
    assert "Posso responder sempre assim" in env[-1][1]
    assert CL.historico(SLUG, PAC)[-1]["papel"] == "assistente"
    assert rodar(DONO.mensagem_do_dono(c, "pode sim"))
    ap = BIB.aprovadas(SLUG)
    assert ap[0]["resposta"] == "Não atendemos aos domingos." and ap[0]["origem"] == "nicho"
    assert ap[0]["aprovado_por"].startswith("WhatsApp")


def test_duvida_sem_modelo_e_uma_pergunta_por_vez(clinica, monkeypatch):
    c, env = clinica
    monkeypatch.setattr(CL, "_ia_aux", lambda pedido, *a, **k: {"mensagem": "Confirmei aqui: tem estacionamento."})
    rodar(BIB.registrar_duvida(c, PAC, "Maria", "tem estacionamento?"))
    rodar(BIB.registrar_duvida(c, "5551977776666", "João", "aceita cheque?"))
    enviadas_resp = [t for tel, t in env if tel == RESP]
    assert len(enviadas_resp) == 1 and "Maria" in enviadas_resp[0]        # Joao espera
    rodar(DONO.mensagem_do_dono(c, "Tem sim, na rua de trás"))
    assert "Posso responder sempre assim" in env[-1][1]                   # ainda nao mandou a do Joao
    rodar(DONO.mensagem_do_dono(c, "não"))
    assert not BIB.aprovadas(SLUG)
    assert "João" in env[-1][1] and "aceita cheque" in env[-1][1]          # agora sim


def test_resposta_do_assistente_com_duvida_avisa_o_responsavel(clinica, monkeypatch, conf):
    c, env = clinica
    CL.salvar_conf(SLUG, conf)
    monkeypatch.setattr(CL, "situacao", lambda c_: "ativa")
    CL.registrar_msg(SLUG, PAC, "paciente", "vocês têm estacionamento?", nome="Maria")

    async def ia(system, msgs, ctx, chave):
        return ("Vou confirmar e te respondo o mais rápido possível. Enquanto isso, posso te ajudar com mais alguma coisa?"
                "\n[DUVIDA: tem estacionamento?]")
    monkeypatch.setattr(CL, "conversar_ia", ia)
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {})
    rodar(CL.responder_paciente(SLUG, PAC))
    assert env[0][0] == PAC and "[DUVIDA" not in env[0][1]
    assert env[1][0] == RESP and "tem estacionamento?" in env[1][1]
    assert CL.conv(SLUG, PAC)["estado"] == "assistente"                   # o atendimento segue


def test_modelo_com_colchete_nao_vai_para_o_paciente(clinica, monkeypatch):
    c, env = clinica
    n = NI.obter_nicho("dentistas")
    n["biblioteca"] = "Quanto custa uma limpeza? | A limpeza custa R$ [valor]. Dá pra fazer na mesma visita."
    NI.salvar_nicho(n)
    monkeypatch.setattr(CL, "_ia_aux", lambda pedido, *a, **k: {"item": 1} if "biblioteca" in pedido
                        else {"mensagem": "Confirmei aqui: a limpeza custa R$ 220."})
    rodar(BIB.registrar_duvida(c, PAC, "Maria", "quanto é a limpeza?"))
    assert "colchetes" in env[-1][1] and "Responda SIM" not in env[-1][1]
    assert rodar(DONO.mensagem_do_dono(c, "sim"))                  # SIM sozinho nao vale
    assert env[-1][0] == RESP and "resposta completa" in env[-1][1]
    assert not any(t == PAC for t, _ in env)
    assert rodar(DONO.mensagem_do_dono(c, "A limpeza custa R$ 220."))
    assert env[-2] == (PAC, "Confirmei aqui: a limpeza custa R$ 220.")
    assert BIB.aprovar(SLUG, "x", "R$ [valor]", "eu", "painel") is None and not BIB.aprovadas(SLUG)


def test_painel_pede_para_completar_o_colchete(clinica):
    c, _ = clinica
    n = NI.obter_nicho("dentistas")
    n["biblioteca"] = "Quem atende? | [Nome e especialidade de quem atende.]\nPosso levar acompanhante? | Pode sim."
    NI.salvar_nicho(n)
    s = {"clinica": c, "usuario": {"email": "a@b"}}
    html = BIB.painel_respostas(editar="", msg="", s=s).body.decode()
    assert "Completar" in html and "Adotar" in html
    r = BIB.painel_resposta_adotar("n1", s=s)
    assert "editar=n1" in r.headers["location"] and not BIB.aprovadas(SLUG)
    BIB.painel_resposta_nova(pergunta="Quem atende?", resposta="[Nome]", origem="nicho", s=s)
    assert not BIB.aprovadas(SLUG)
    BIB.painel_resposta_nova(pergunta="Quem atende?", resposta="A Dra. Ana.", origem="nicho", s=s)
    assert BIB.aprovadas(SLUG)[0]["resposta"] == "A Dra. Ana."
