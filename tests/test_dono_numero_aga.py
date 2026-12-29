"""O dono fala com a AGA pelo número de vendas: as 7 perguntas, os avisos e as respostas dele passam por lá,
mesmo quando o WhatsApp dele é o mesmo que a clínica conectou."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import clinicas as CL
import dono as DONO
from conftest import SLUG

UNICO = "5551999998888"          # o WhatsApp da clínica é o mesmo do dono
AGA = CL.WHATSAPP_VENDAS


@pytest.fixture
def cena(conf, monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "bot_ativo": True, "recepcao_tel": UNICO,
         "webhook_chave": "k", "situacao": "ativa"}
    CL.salvar_clinica(c)
    CL.R.sadd("cl:index", SLUG)
    aga, clinica = [], []

    async def pela_aga(tel, texto):
        aga.append((tel, texto))
        return True

    async def pela_clinica(c_, tel, texto):
        clinica.append((tel, texto))
        return True
    monkeypatch.setattr(CL, "enviar_whatsapp_vendas", pela_aga)
    monkeypatch.setattr(CL, "enviar", pela_clinica)
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"campo": None})
    return c, aga, clinica


def rodar(co):
    return asyncio.run(co)


def test_ativacao_inteira_com_um_so_numero(cena):
    c, aga, clinica = cena
    rodar(DONO.iniciar(c))
    # o aviso chega sem o 9 extra, como o WhatsApp do RS costuma mandar
    for r in ["Eu mesmo", "sim", "8h às 18h", "R$ 150", "Particular", "Pix", "sim", "Não"]:
        assert rodar(DONO.mensagem_no_numero_da_aga("555199998888", r))
    f = CL.obter_conf(SLUG)
    assert f["responsavel"] == "Eu mesmo" and f["primeiro_preco"] == "R$ 150"
    assert not DONO.em_ativacao(SLUG) and aga[-1][1].startswith("Pronto")
    assert {t for t, _ in aga} == {UNICO} and not clinica


def test_avisos_saem_pela_aga_e_paciente_continua_pela_clinica(cena):
    c, aga, clinica = cena
    rodar(CL.avisar_recepcao(c, "Um paciente precisa da equipe."))
    assert aga == [(UNICO, "Um paciente precisa da equipe.")] and not clinica


def test_se_a_aga_nao_consegue_mandar_vai_pela_clinica(cena, monkeypatch):
    c, _, clinica = cena

    async def fora(tel, texto):
        return False
    monkeypatch.setattr(CL, "enviar_whatsapp_vendas", fora)
    assert rodar(CL.enviar_dono(c, UNICO, "aviso")) and clinica == [(UNICO, "aviso")]


@pytest.mark.parametrize("de_mim", [False, True])
@pytest.mark.parametrize("numero", CL.variantes_tel(AGA))
def test_conversa_com_a_aga_nao_vira_paciente_da_clinica(cena, monkeypatch, de_mim, numero):
    chamou = []
    monkeypatch.setattr(CL, "agendar_resposta", lambda s, t: chamou.append(t))
    app = FastAPI()
    app.include_router(CL.router)
    corpo = {"event": "messages.upsert", "instance": "x", "data": {
        "key": {"remoteJid": f"{numero}@s.whatsapp.net", "fromMe": de_mim, "id": "A1"}, "message": {"conversation": "1/7. Pergunta"}}}
    assert TestClient(app).post(f"/webhook/clinica/{SLUG}/k", json=corpo).json() == {"status": "ignorado"}
    assert not chamou and not CL.historico(SLUG, numero)


def test_quem_nao_e_dono_segue_na_conversa_de_vendas(cena):
    c, aga, _ = cena
    assert not rodar(DONO.mensagem_no_numero_da_aga("5511988887777", "1"))
    CL.salvar_clinica({**c, "situacao": "pendente"})
    assert not rodar(DONO.mensagem_no_numero_da_aga(UNICO, "1"))       # ainda não pagou: é lead
    assert not aga


def test_pergunta_do_dono_para_a_aga_nunca_vai_para_o_paciente(cena):
    c, aga, clinica = cena
    CL.R.rpush(CL.K(SLUG, "duvidas_fila"), "d1")
    CL.R.hset(CL.K(SLUG, "duvidas"), "d1", '{"tel": "5511977776666", "pergunta": "Atende criança?", "enviada": "1"}')
    assert not rodar(DONO.mensagem_no_numero_da_aga(UNICO, "Quando vence a minha mensalidade?"))
    assert CL.R.llen(CL.K(SLUG, "duvidas_fila")) == 1 and not clinica
