"""Oportunidades: observa uma semana, sugere no resumo, aplica com o sim do dono."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import clinicas as CL
import dono as DONO
import oportunidades as OP
import rotinas as RT
from conftest import SLUG

PAC = "5551988887777"
DONO_TEL = "5551999998888"


@pytest.fixture
def clinica(conf, monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "bot_ativo": True, "recepcao_tel": "51999998888", "webhook_chave": "k"}
    CL.salvar_clinica(c)
    CL.salvar_conf(SLUG, conf)
    env = []

    async def enviar(c_, tel, texto):
        env.append((tel, texto))
        return True
    monkeypatch.setattr(CL, "enviar", enviar)
    monkeypatch.setattr(CL, "situacao", lambda c_: "ativa")
    return c, env


def br(d, h):
    return datetime(2026, 11, d, h, tzinfo=timezone(timedelta(hours=-3)))


def test_tags_somem_da_mensagem_e_casos_sao_contados(clinica):
    txt, _, _ = CL.interpretar_resposta("Temos sim!\n[OPORTUNIDADE: indicacao | veio pelo Instagram]\n[AVISAR: chegou por indicação]")
    assert txt == "Temos sim!"
    OP.registrar(SLUG, PAC, "[OPORTUNIDADE: indicacao | veio pelo Instagram]")
    assert CL.R.zcard(CL.K(SLUG, "oport", "indicacao")) == 1
    assert OP.avisos("oi [AVISAR: chegou por indicação]") == ["chegou por indicação"]


def test_primeira_semana_so_observa_depois_sugere_e_aplica(clinica, relogio, conf):
    c, env = clinica
    relogio.ajustar(br(23, 10).astimezone(timezone.utc))
    OP.registrar(SLUG, PAC, "[OPORTUNIDADE: indicacao | instagram]")
    assert OP.sugestao_da_semana(SLUG, br(28, 12)) == ""              # primeira semana
    relogio.ajustar(br(30, 10).astimezone(timezone.utc))
    OP.registrar(SLUG, "5551911111111", "[OPORTUNIDADE: indicacao]")
    OP.registrar(SLUG, "5551922222222", "[OPORTUNIDADE: indicacao]")
    relogio.ajustar(br(28, 12).astimezone(timezone.utc) + timedelta(days=7))
    asyncio.run(RT.resumos(CL.agora()))
    assert env[-1][0] == DONO_TEL and "2 pessoas chegaram por indicação" in env[-1][1]
    assert asyncio.run(DONO.mensagem_do_dono(c, "sim"))
    p = CL.montar_prompt(c, conf)
    assert "REGRAS QUE O DONO ACEITOU" in p and "[AVISAR: chegou por indicação]" in p
    assert OP.sugestao_da_semana(SLUG, CL.agora()) == ""              # nao sugere de novo


def test_aviso_vai_para_o_responsavel_sem_pausar(clinica, monkeypatch):
    c, env = clinica
    CL.registrar_msg(SLUG, PAC, "paciente", "a Ana me indicou, quanto é a limpeza?", nome="Maria")

    async def ia(system, msgs, ctx, chave):
        return "Oi, Maria! A limpeza é R$ 150.\n[AVISAR: chegou por indicação]"
    monkeypatch.setattr(CL, "conversar_ia", ia)
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"pessoal": False})
    asyncio.run(CL.responder_paciente(SLUG, PAC))
    assert env[0] == (PAC, "Oi, Maria! A limpeza é R$ 150.")
    assert CL.tel_br(env[1][0]) == DONO_TEL and env[1][1].startswith("Chegou por indicação.")
    assert CL.conv(SLUG, PAC)["estado"] == "assistente"
