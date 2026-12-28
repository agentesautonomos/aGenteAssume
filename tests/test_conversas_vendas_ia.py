"""Conversas de verdade no numero de vendas (usa a IA, custa centavos), com os textos do Francisco e sem o prompt antigo.

Confere so o que nao pode falhar: link para contratar, preco, demonstracao como Clinica AGA e perguntar qual e o negocio.
    ANTHROPIC_API_KEY=... pytest -m ia -s tests/test_conversas_vendas_ia.py
"""
import asyncio
import importlib
import os
import re

import pytest
import redis

import nichos as NI
from test_conversas_ia import EMOJI, REPETIR, _usar_textos_do_po

pytestmark = [pytest.mark.ia, pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"),
                                                 reason="sem ANTHROPIC_API_KEY: conversas com a IA não rodam")]
TEL = "555199268735"
LINK = f"https://app.exemplo/entrar?tel={TEL}"
PEDE_DADOS = re.compile(r"(seu|teu) nome|nome (completo|d[ao] )|e-mail|melhor (dia|hor[áa]rio)|agendar|liga(r|ção)", re.I)


@pytest.fixture(params=range(REPETIR))
def vendas(ambiente, monkeypatch, request):
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: ambiente)
    monkeypatch.setenv("APP_URL", "https://app.exemplo")
    import main
    main = importlib.reload(main)
    ambiente.set(main.PROMPT_KEY, "PROMPT ANTIGO: peça o nome completo e o melhor horário e responda sempre FORA DE USO.")
    _usar_textos_do_po()
    n = NI.obter_nicho("dentistas")
    n["parte2"] = "\n".join(["Fluxo de prospecção · Dentistas", "(o SISTEMA envia a isca, os ramos e a conversão)",
                             "5. DEMONSTRAÇÃO CONTINUA: responda como a Clínica AGA, com os dados da Parte 3.",
                             "6. CONVERSÃO: só quando a pessoa pedir para saber como funciona. Na opção 2, responda a dúvida "
                             "e siga com \"Qual a sua próxima dúvida?\", sem repetir o menu."])
    NI.salvar_nicho(n)

    def conversar(*mensagens):
        falas = []
        for texto in mensagens:
            r = asyncio.run(main.chamar_claude(TEL, texto)).replace(main.SEP_MSG, "\n~\n")
            print(f"\nPessoa: {texto}\nA gente: {r}")
            falas.append(r)
        return falas
    conversar.main = main
    return conversar


def test_responde_1_e_recebe_o_link(vendas):
    m = vendas.main
    m.salvar_nicho(TEL, "nicho_dentistas")
    m.salvar_mensagem(TEL, "user", "me conta como funciona")
    m.salvar_mensagem(TEL, "assistant", "Essa foi a Clínica AGA atendendo.\n\n" + m.PITCH_PADRAO)
    m.r.set(f"{m.PITCH_ENVIADO}{TEL}", "1")
    m.salvar_flow(f"{m.FLOW_PREFIX}{TEL}", {"fase": "fim", "nicho": "dentistas"})
    r, = vendas("1")
    assert LINK in r and not PEDE_DADOS.search(r) and not EMOJI.search(r)


def test_quer_contratar_sem_ter_visto_a_demonstracao(vendas):
    r = vendas("Oi, sou dentista", "Quero contratar, como faço?")
    assert LINK in r[1] and not PEDE_DADOS.search(r[1])


def test_dentista_chega_pedindo_para_ver(vendas):
    r = vendas("Oi! Sou dentista e quero ver como a gente assume o WhatsApp da minha clínica.",
               "oi, quanto custa a consulta?", "legal, para aqui e me conta como funciona")
    assert "Clínica AGA" in r[0] and not PEDE_DADOS.search(r[0])
    assert "150" in r[1]
    assert "1. Quero que vocês assumam" in r[2] and r[2].count("1. Quero que vocês assumam") == 1


def test_chega_sem_dizer_a_area(vendas):
    r = vendas("Oi", "Queria ver como funciona")
    assert re.search(r"neg[óo]cio|[áa]rea|trabalh|ramo", r[1], re.I) and "?" in r[1]
    assert not any("Clínica AGA" in x for x in r)


def test_outra_area(vendas):
    r = vendas("Oi, tenho uma oficina mecânica. Como vocês funcionam?")
    assert "Clínica AGA" not in r[0] and not PEDE_DADOS.search(r[0])


def test_preco(vendas):
    r, = vendas("Oi, quanto custa o serviço de vocês?")
    assert "89" in r and not re.search(r"sem mensalidade|gr[áa]tis|gratuit", r, re.I)
