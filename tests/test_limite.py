"""Contagem de mensagens por clínica e aviso interno ao passar do limite do plano."""
import asyncio

import clinicas as CL
import rotinas as RT
from conftest import SLUG


def test_conta_e_avisa_uma_vez(monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "limite_mensagens": 2}
    CL.salvar_clinica(c)
    avisos = []

    async def avisar(texto, assunto=""):
        avisos.append(texto)
    monkeypatch.setattr(CL, "avisar_equipe_aga", avisar)
    for _ in range(3):
        CL.registrar_msg(SLUG, "5551988887777", "assistente", "oi")
    CL.registrar_msg(SLUG, "5551988887777", "paciente", "oi")          # do paciente nao conta
    u = CL.uso_do_mes(c)
    assert u["mensagens"] == 3 and u["acima"] == 1 and u["excedente_reais"] == 0.02
    asyncio.run(RT.alertas_de_limite(CL.agora()))
    asyncio.run(RT.alertas_de_limite(CL.agora()))
    assert len(avisos) == 1 and "passou do limite" in avisos[0]
    assert "1 acima do limite" in CL.html_uso(c)


def test_limite_padrao_do_plano():
    assert CL.limite_mensagens({}) == CL.LIMITE_PADRAO
    CL.R.set("cl:plano", '{"limite": "500"}')
    assert CL.limite_mensagens({}) == 500
