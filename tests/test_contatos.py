"""Quais conversas o assistente assume: regra dos 6 meses, conversa pessoal e contato excluído."""
import asyncio
from datetime import timedelta

import pytest

import clinicas as CL
import contatos as CT
from conftest import SLUG

PAC = "5551988887777"
RESP = "5551999998888"


@pytest.fixture
def clinica(conf, monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "bot_ativo": True, "recepcao_tel": "51999998888", "webhook_chave": "k"}
    CL.salvar_clinica(c)
    CL.salvar_conf(SLUG, conf)
    env, ia = [], []

    async def enviar(c_, tel, texto):
        env.append((tel, texto))
        return True

    async def conversar(system, msgs, ctx, chave):
        ia.append(msgs)
        return "Oi! Aqui é da Clínica Sorriso. Em que posso te ajudar?"
    monkeypatch.setattr(CL, "enviar", enviar)
    monkeypatch.setattr(CL, "conversar_ia", conversar)
    monkeypatch.setattr(CL, "situacao", lambda c_: "ativa")
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"pessoal": False})
    return c, env, ia


def rodar(co):
    return asyncio.run(co)


def iso(dias_atras: int) -> str:
    return (CL.agora() - timedelta(days=dias_atras)).isoformat(timespec="seconds")


def test_contato_novo_e_atendido(clinica):
    c, env, ia = clinica
    CL.registrar_msg(SLUG, PAC, "paciente", "quanto custa a limpeza?")
    rodar(CL.responder_paciente(SLUG, PAC))
    assert ia and env[-1][0] == PAC


def test_dono_falou_ha_menos_de_6_meses_fica_com_o_dono(clinica):
    c, env, ia = clinica
    CL.registrar_msg(SLUG, PAC, "paciente", "oi, tudo bem?")
    CT.registrar_dono(SLUG, PAC, iso(30))
    rodar(CL.responder_paciente(SLUG, PAC))
    assert not ia and not env
    info = CL.conv(SLUG, PAC)
    assert info["estado"] == "humano" and info["assumido_por"] == "conversa do dono"


def test_dono_falou_ha_mais_de_6_meses_o_assistente_assume(clinica):
    c, env, ia = clinica
    CL.registrar_msg(SLUG, PAC, "paciente", "oi, queria marcar")
    CL.assumir(SLUG, PAC, "celular da clínica")
    CT.registrar_dono(SLUG, PAC, iso(200))
    rodar(CL.responder_paciente(SLUG, PAC))
    assert ia and CL.conv(SLUG, PAC)["estado"] == "assistente"


def test_historico_da_evolution_conta_como_dono(clinica, monkeypatch):
    c, env, ia = clinica
    c.update({"provedor": "evolution", "evo_instance": "aga-teste"})
    CL.salvar_clinica(c)
    monkeypatch.setattr(CL, "evo_configurada", lambda c_: True)
    ts = int((CL.agora() - timedelta(days=10)).timestamp())

    async def evo(metodo, caminho, corpo=None, timeout=20):
        assert "findMessages" in caminho and corpo["where"]["key"]["fromMe"] is True
        return 200, {"messages": {"records": [{"key": {"id": "x"}, "messageTimestamp": ts}]}}
    monkeypatch.setattr(CL, "_evo", evo)
    CL.registrar_msg(SLUG, PAC, "paciente", "oi amor")
    rodar(CL.responder_paciente(SLUG, PAC))
    assert not ia and CL.conv(SLUG, PAC)["assumido_por"] == "conversa do dono"


def test_conversa_pessoal_nao_responde_avisa_e_exclui(clinica, monkeypatch):
    c, env, ia = clinica
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"pessoal": True})
    CL.registrar_msg(SLUG, PAC, "paciente", "sua sumida, adorei a noite de ontem", nome="Bia")
    rodar(CL.responder_paciente(SLUG, PAC))
    assert not ia
    assert env == [(RESP, "Chegou uma conversa pessoal de Bia, deixei com você.")]
    assert CL.conv(SLUG, PAC).get("excluido") == "1"
    CL.registrar_msg(SLUG, PAC, "paciente", "quanto custa a limpeza?")
    rodar(CL.responder_paciente(SLUG, PAC))
    assert not ia                                            # nunca mais entra


def test_oi_sozinho_nao_e_pessoal_nem_chama_a_ia_auxiliar(clinica, monkeypatch):
    c, env, ia = clinica
    def proibido(*a, **k):
        raise AssertionError("nao devia classificar")
    monkeypatch.setattr(CL, "_ia_aux", proibido)
    CL.registrar_msg(SLUG, PAC, "paciente", "Oi!")
    rodar(CL.responder_paciente(SLUG, PAC))
    assert ia


def test_mensagem_pelo_celular_registra_o_dono(clinica):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(CL.router)
    TestClient(app).post(f"/webhook/clinica/{SLUG}/k", json={"type": "ReceivedCallback", "phone": PAC, "fromMe": True,
                                                              "text": {"message": "oi Bia"}})
    info = CL.conv(SLUG, PAC)
    assert info.get("ultimo_dono_em") and info["estado"] == "humano"


def test_numero_da_lista_nunca_atender_nao_recebe_resposta(clinica):
    c, env, ia = clinica
    cf = CL.obter_conf(SLUG)
    cf["nunca_atender"] = "Mãe (51) 98888-7777"
    CL.salvar_conf(SLUG, cf)
    CL.registrar_msg(SLUG, PAC, "paciente", "filho, vem jantar hoje?")
    rodar(CL.responder_paciente(SLUG, PAC))
    assert not ia and not any(t == PAC for t, _ in env)
    assert CT.lista_nunca(CL.obter_conf(SLUG)) >= {PAC}
