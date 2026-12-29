"""Ativação pelo WhatsApp (7 confirmações) e mudança da ficha por mensagem do dono."""
import asyncio

import pytest

import clinicas as CL
import dono as DONO
import nichos as NI
from conftest import SLUG

DONO_TEL = "5551999998888"


@pytest.fixture
def clinica(conf, monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "bot_ativo": True, "recepcao_tel": "51999998888",
         "webhook_chave": "k", "situacao": "ativa"}
    CL.salvar_clinica(c)
    cf = CL.obter_conf(SLUG)
    cf["funcionamento"] = ""
    CL.salvar_conf(SLUG, cf)
    enviadas = []

    async def enviar(c_, tel, texto):
        enviadas.append((tel, texto))
        return True
    monkeypatch.setattr(CL, "enviar", enviar)
    monkeypatch.setattr(CL, "situacao", lambda c_: "ativa")
    return c, enviadas


def rodar(co):
    return asyncio.run(co)


def test_ativacao_faz_as_7_perguntas_e_preenche_a_ficha(clinica):
    c, env = clinica
    assert rodar(DONO.iniciar(c))
    assert env[-1][0] == DONO_TEL
    assert "Rua das Flores" not in env[-1][1]                  # 1a pergunta: responsavel, sem sugestao
    respostas = ["Eu mesmo", "sim", "Seg a sex 8h às 18h", "Avaliação R$ 150", "Só particular", "Pix e cartão",
                 "Pode marcar direto"]
    for i, r in enumerate(respostas, 1):
        if i == 2:
            assert "Do que a gente conhece do seu negócio: Rua das Flores" in env[-1][1]
            assert "Google" not in env[-1][1]
        rodar(DONO.responder_ativacao(c, r))
    assert "nunca devo atender" in env[-1][1] and DONO._falta_a_opcional(SLUG)     # passo opcional
    rodar(DONO.responder_ativacao(c, "Mãe 51 98888-7777\nJoão (51) 97777-6666"))
    assert "Anotei 2 números" in env[-1][1]
    import contatos as CT
    assert "5551988887777" in CT.lista_nunca(CL.obter_conf(SLUG))
    f = CL.obter_conf(SLUG)
    assert f["endereco"] == "Rua das Flores, 100, São Paulo"   # confirmou a sugestao
    assert f["funcionamento"] == "Seg a sex 8h às 18h"
    assert f["primeiro_preco"] == "Avaliação R$ 150" and f["encaixe_regra"] == DONO.ENCAIXE_SIM
    assert DONO.estado(SLUG).get("fim") and not DONO.em_ativacao(SLUG)
    assert "Pronto" in env[-1][1]


def test_preco_nunca_e_sugerido(clinica):
    c, env = clinica
    cf = CL.obter_conf(SLUG)
    cf["primeiro_preco"] = "R$ 999"
    CL.salvar_conf(SLUG, cf)
    txt, sug = DONO.texto_pergunta(c, 4)
    assert not sug and "999" not in txt


def test_perguntas_vem_do_nicho(clinica):
    c, _ = clinica
    n = NI.obter_nicho("dentistas")
    n["perguntas_ativacao"] = "Quem responde as dúvidas?\nOnde fica?"
    NI.salvar_nicho(n)
    p = DONO.perguntas(c)
    assert p[0] == "Quem responde as dúvidas?" and p[2] == DONO.TEMAS[2][2]


def test_dono_muda_a_ficha_por_mensagem(clinica, monkeypatch):
    c, env = clinica
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"campo": "primeiro_preco", "valor": "Consulta R$ 180"})
    assert rodar(DONO.mensagem_do_dono(c, "a consulta agora é R$ 180"))
    assert CL.obter_conf(SLUG)["primeiro_preco"] == "Consulta R$ 180"
    assert "Consulta R$ 180" in env[-1][1]
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"campo": "emoji", "valor": "sim"})
    rodar(DONO.mensagem_do_dono(c, "pode usar emoji"))
    assert CL.obter_conf(SLUG)["emoji"] == "1"
    pr = CL.montar_prompt(c, CL.obter_conf(SLUG))
    assert "permite usar emoji" in pr and "sem emoji" not in pr


def test_mensagem_do_dono_que_nao_e_ficha_segue_normal(clinica, monkeypatch):
    c, env = clinica
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"campo": None})
    assert not rodar(DONO.mensagem_do_dono(c, "oi, quero marcar uma limpeza"))


def test_eh_dono(clinica):
    c, _ = clinica
    assert DONO.eh_dono(c, "5551999998888") and DONO.eh_dono(c, "555199998888")
    assert not DONO.eh_dono(c, "5551988887777")
    assert not DONO.eh_dono({**c, "recepcao_tel": ""}, "5551999998888")


def test_webhook_manda_resposta_da_ativacao_para_o_dono_e_nao_para_a_conversa(clinica, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    c, env = clinica
    rodar(DONO.iniciar(c))
    app = FastAPI()
    app.include_router(CL.router)
    cli = TestClient(app)
    corpo = {"type": "ReceivedCallback", "phone": DONO_TEL, "text": {"message": "Eu mesmo"}}
    assert cli.post(f"/webhook/clinica/{SLUG}/k", json=corpo).status_code == 200
    assert CL.obter_conf(SLUG)["responsavel"] == "Eu mesmo"
    assert not CL.historico(SLUG, DONO_TEL)               # nao virou conversa de paciente
    chamou = []
    monkeypatch.setattr(CL, "agendar_resposta", lambda s, t: chamou.append(t))
    corpo = {"type": "ReceivedCallback", "phone": "5551988887777", "text": {"message": "oi"}}
    cli.post(f"/webhook/clinica/{SLUG}/k", json=corpo)
    assert chamou == ["5551988887777"]


def test_passo_opcional_aceita_nao(clinica):
    c, env = clinica
    rodar(DONO.iniciar(c))
    for r in ["Eu mesmo", "sim", "8h às 18h", "R$ 150", "Particular", "Pix", "Direto"]:
        rodar(DONO.responder_ativacao(c, r))
    rodar(DONO.responder_ativacao(c, "Não"))
    assert env[-1][1].startswith("Pronto")
    assert CL.obter_conf(SLUG)["encaixe_regra"] == "Direto" and not DONO.em_ativacao(SLUG)
    assert not (CL.obter_conf(SLUG).get("nunca_atender") or "")


def test_setima_pergunta_nao_e_sem_encaixe(clinica):
    c, env = clinica
    rodar(DONO.iniciar(c))
    for r in ["Eu mesmo", "sim", "8h às 18h", "R$ 150", "Particular", "Pix", "Não, só com horário marcado"]:
        rodar(DONO.responder_ativacao(c, r))
    assert CL.obter_conf(SLUG)["encaixe_regra"] == ""
    assert "encaixado" in DONO.TEMAS[6][2]
