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


def test_queda_do_whatsapp_da_clinica_avisa_uma_vez_e_a_volta(clinica, monkeypatch):
    avisos, estado = [], {"e": "desconectado"}

    async def avisar(texto, assunto=""):
        avisos.append(texto)

    async def status(c_):
        return {"estado": estado["e"], "detalhe": "QR Code"}
    monkeypatch.setattr(CL, "avisar_equipe_aga", avisar)
    monkeypatch.setattr(CL, "status_conexao", status)
    t0 = CL.agora()
    asyncio.run(RT.quedas_de_whatsapp(t0))
    asyncio.run(RT.quedas_de_whatsapp(t0 + timedelta(minutes=5)))
    assert len(avisos) == 1 and "caiu" in avisos[0]
    estado["e"] = "erro"                                       # nao deu para consultar: nao conta
    asyncio.run(RT.quedas_de_whatsapp(t0 + timedelta(minutes=10)))
    estado["e"] = "conectado"
    asyncio.run(RT.quedas_de_whatsapp(t0 + timedelta(minutes=20)))
    assert len(avisos) == 2 and "voltou" in avisos[1] and "20 min" in avisos[1]


def test_aviso_da_equipe_vai_pelo_telegram(monkeypatch):
    import httpx
    enviados = []

    class Cli:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            enviados.append((url, json))
            return type("R", (), {"status_code": 200, "text": "ok"})()
    monkeypatch.setattr(httpx, "AsyncClient", Cli)
    monkeypatch.setattr(CL, "AVISO_EMAIL", "")
    monkeypatch.setattr(CL, "AVISO_WHATSAPP", "")
    asyncio.run(CL.avisar_equipe_aga("teste", "Assunto"))
    assert not enviados                                        # sem as variaveis, nada
    monkeypatch.setattr(CL, "TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(CL, "TELEGRAM_CHAT_ID", "42")
    asyncio.run(CL.avisar_equipe_aga("O WhatsApp caiu", "WhatsApp de clínica caiu"))
    assert enviados[0][0].endswith("/bot123:abc/sendMessage") and enviados[0][1]["chat_id"] == "42"
    assert "O WhatsApp caiu" in enviados[0][1]["text"]
