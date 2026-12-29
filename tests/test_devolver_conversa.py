"""Devolver ao assistente, no painel, vale mais que a regra dos 6 meses."""
import asyncio

import clinicas as CL
import contatos as CT
from conftest import SLUG

PAC = "5551988887777"


def test_devolver_no_painel_faz_o_assistente_voltar(conf, monkeypatch):
    c = {"slug": SLUG, "nome": "Clínica Sorriso", "bot_ativo": True, "situacao": "ativa"}
    CL.salvar_clinica(c)

    async def historico(*a):
        return CL.agora().isoformat()
    monkeypatch.setattr(CT, "historico_do_dono_evolution", historico)
    CL.registrar_msg(SLUG, PAC, "paciente", "Oi")
    assert not asyncio.run(CT.pode_assumir(c, PAC))
    CL.painel_devolver(PAC, {"clinica": c})
    assert asyncio.run(CT.pode_assumir(c, PAC)) and CL.conv(SLUG, PAC)["estado"] == "assistente"
    CT.registrar_dono(SLUG, PAC)                     # a equipe respondeu pelo celular de novo
    assert not asyncio.run(CT.pode_assumir(c, PAC))
