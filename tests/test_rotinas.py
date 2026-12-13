"""Resumo de sábado, mensagem de segunda e retomada do cliente final."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import clinicas as CL
import rotinas as RT
from conftest import SLUG, Relogio

PAC = "5551988887777"
DONO = "5551999998888"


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
    monkeypatch.setattr(CL, "_ia_aux", lambda *a, **k: {"mensagem": "Oi, Maria! Ainda posso te ajudar com a limpeza? Posso ver um horário."})
    return c, env


def br(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone(timedelta(hours=-3)))


def em(relogio, quando):
    relogio.ajustar(quando.astimezone(timezone.utc))


def test_conta_do_resumo_segue_o_handoff(clinica, relogio, conf):
    # seg 23/11 10h (no horario) e seg 23/11 22h (fora): 3 + 4
    em(relogio, br(2026, 11, 23, 10))
    CL.registrar_msg(SLUG, "5551911111111", "paciente", "oi")
    em(relogio, br(2026, 11, 23, 22))
    CL.registrar_msg(SLUG, "5551922222222", "paciente", "oi")
    CL.contar(SLUG, "agendamentos", 6)
    n = RT.numeros_da_semana(SLUG, conf, br(2026, 11, 28, 12))
    assert n["preocupacoes"] == 7 and n["passos"] == 6 and n["parou"] == 0
    semana = RT.horario_semana(conf)          # Ana seg a sex 8-12,14-18 + Fabio 14-18: 40h
    assert RT.horas_funcionamento(semana) == 40 and n["horas"] == 168 - 40 + 8
    txt = RT.texto_resumo(clinica[0], n)
    assert "deixou de se preocupar 7 vezes" in txt and "E 6 pacientes novos já estão na sua agenda." in txt
    assert "Contatos perdidos: 0." in txt and txt.endswith("A gente assume. Você só ganha.")


def test_resumo_sai_no_sabado_uma_vez(clinica, relogio):
    c, env = clinica
    em(relogio, br(2026, 11, 28, 12, 5))
    asyncio.run(RT.resumos(CL.agora()))
    asyncio.run(RT.resumos(CL.agora()))
    assert len(env) == 1 and env[0][0] == DONO and env[0][1].startswith("Oi! A sua semana com a AGA")


def test_segunda_sem_ninguem_novo(clinica, relogio):
    c, env = clinica
    em(relogio, br(2026, 11, 30, 8, 10))
    asyncio.run(RT.resumos(CL.agora()))
    assert env[-1][1].endswith("Pode focar no seu trabalho.")


def test_retomada_2h_depois_manha_seguinte_e_parou_no_meio(clinica, relogio):
    c, env = clinica
    em(relogio, br(2026, 11, 24, 9))
    CL.registrar_msg(SLUG, PAC, "paciente", "quanto custa a limpeza?", nome="Maria")
    CL.registrar_msg(SLUG, PAC, "assistente", "A limpeza é R$ 150. Qual dia fica melhor?")
    em(relogio, br(2026, 11, 24, 10))
    asyncio.run(RT.retomadas(CL.agora()))
    assert not env                                         # ainda nao deu 2h
    em(relogio, br(2026, 11, 24, 11, 5))
    asyncio.run(RT.retomadas(CL.agora()))
    assert env[-1][0] == PAC and "Maria" in env[-1][1]
    em(relogio, br(2026, 11, 24, 16))
    asyncio.run(RT.retomadas(CL.agora()))
    assert len(env) == 1                                   # no maximo uma por dia
    em(relogio, br(2026, 11, 25, 9))
    asyncio.run(RT.retomadas(CL.agora()))
    assert len(env) == 2
    em(relogio, br(2026, 11, 26, 9))
    asyncio.run(RT.retomadas(CL.agora()))
    assert len(env) == 2 and CL.R.zcard(CL.K(SLUG, "parou_no_meio")) == 1


def test_retomada_nao_sai_fora_do_horario_nem_com_consulta(clinica, relogio, conf):
    c, env = clinica
    em(relogio, br(2026, 11, 24, 16))
    CL.registrar_msg(SLUG, PAC, "paciente", "quanto custa?")
    CL.registrar_msg(SLUG, PAC, "assistente", "R$ 150.")
    em(relogio, br(2026, 11, 24, 21))
    asyncio.run(RT.retomadas(CL.agora()))
    assert not env                                         # fora do horario
    import agenda as AG
    from conftest import ANA
    from datetime import date
    AG.reservar(SLUG, conf, ANA, date(2026, 11, 27), "09:00", {"paciente": "Maria", "tel": PAC})
    em(relogio, br(2026, 11, 25, 9))
    asyncio.run(RT.retomadas(CL.agora()))
    assert not env                                         # ja tem o proximo passo
