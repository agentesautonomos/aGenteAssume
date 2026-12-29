"""Numero de vendas: responde com as Partes 1, 2 e 3 do Francisco e as instrucoes do sistema, sem o prompt antigo."""
import importlib
from types import SimpleNamespace

import fakeredis
import pytest
import redis

import nichos as NI

TEL = "555199268735"


@pytest.fixture
def m(monkeypatch):
    falso = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: falso)
    monkeypatch.setattr(NI, "R", falso)
    monkeypatch.setenv("APP_URL", "https://app.exemplo")
    import main
    main = importlib.reload(main)
    main.pedidos = []

    def criar(**k):
        main.pedidos.append(k)
        return SimpleNamespace(content=[SimpleNamespace(text="NENHUM")],
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))
    monkeypatch.setattr(main, "client", SimpleNamespace(messages=SimpleNamespace(create=criar)))
    falso.set(main.PROMPT_KEY, "PROMPT ANTIGO AgenteLab ETAPA 5: peça nome completo e melhor horário")
    NI.salvar_parte1("TOM GERAL da {negócio}")
    n = NI.obter_nicho("dentistas")
    n.update(parte2="FLUXO DENTISTAS. Resposta à opção 1: entre em [link].", parte3="MANUAL da {negócio}", parte3_demo="FICHA DE EXEMPLO R$ 900")
    NI.salvar_nicho(n)
    return main


def _system(m, texto="Oi"):
    import asyncio
    asyncio.run(m.chamar_claude(TEL, texto))
    return m.pedidos[-1]["system"]


def test_prompt_antigo_nao_entra_mais(m):
    s = _system(m)
    assert "PROMPT ANTIGO" not in s and "AgenteLab" not in s and "PrimeiraMente" not in s
    assert s.index("TOM GERAL da A Gente Assume") < s.index("NESTE NÚMERO")
    assert m.prompt_antigo().startswith("PROMPT ANTIGO")        # continua guardado


def test_sem_saber_a_area_pergunta_qual_e_o_negocio(m):
    s = _system(m)
    assert "ainda não sabe qual é o negócio" in s and "etapa 0 da Parte 2" in s
    assert "FLUXO DENTISTAS" in s and "FICHA DE EXEMPLO" in s      # sem nicho, a demonstração é com a Clínica AGA


def test_dentista_recebe_as_tres_partes_na_ordem(m):
    m.salvar_nicho(TEL, "nicho_dentistas")
    s = _system(m, "sou dentista")
    assert s.index("TOM GERAL") < s.index("FLUXO DENTISTAS") < s.index("MANUAL da Clínica AGA") < s.index("NESTE NÚMERO")
    assert "ainda não sabe qual é o negócio" not in s


def test_link_e_preco_sempre_presentes(m):
    s = _system(m)
    assert f"https://app.exemplo/entrar?tel={TEL}" in s and "R$ 89" in s and "sem perguntar nada" in s


def test_conversao_ja_enviada_nao_repete(m):
    assert "[CONVERSAO]" in _system(m)
    m.r.set(f"{m.PITCH_ENVIADO}{TEL}", "1")
    s = _system(m)
    assert "[CONVERSAO]" not in s and "não repita" in s


def test_sem_parte1_nao_volta_para_o_prompt_antigo(m):
    NI.salvar_parte1("")
    s = _system(m)
    assert "PROMPT ANTIGO" not in s and "A Gente Assume" in s and "NESTE NÚMERO" in s


def test_primeiro_contato_nao_cita_o_nome_antigo(m):
    for pend, nicho in (({"nome": "Ana", "demora_seg": 9}, "nicho_dentistas"), ({"nicho_texto": "oficina"}, None), ({}, None)):
        m.r.set(f"{m.CONTATO_PEND_PREFIX}{TEL}", __import__("json").dumps(pend))
        (m.salvar_nicho(TEL, nicho) if nicho else m.r.delete(f"{m.NICHO_PREFIX}{TEL}"))
        b = m.bloco_primeiro_contato(TEL)
        assert "AgenteLab" not in b and "ETAPA" not in b


def test_falar_em_consulta_nao_vira_interessado(m):
    _system(m, "quero marcar uma consulta")
    assert not m.r.keys(f"{m.CONSULTA_PREFIX}*")


def test_dentista_que_chega_sozinho_ja_entra_no_nicho(m):
    s = _system(m, "Oi! Sou dentista e quero ver como a gente assume o WhatsApp da minha clínica.")
    assert "MANUAL da Clínica AGA" in s and "Você é a Clínica AGA" in s
    assert m._nicho_pelas_palavras("tenho uma oficina mecânica") is None


def test_area_sem_nicho_cadastrado_usa_a_segunda_mensagem(m):
    m.r.set(f"{m.LEAD_INFO_PREFIX}{TEL}", __import__("json").dumps({"nicho_texto": "oficina", "sem_script": True}))
    s = _system(m)
    assert "A área desta pessoa é oficina" in s and "Não pergunte a área" in s and "ainda não sabe" not in s


def test_link_entra_no_texto_da_parte2(m):
    s = _system(m)
    assert f"entre em https://app.exemplo/entrar?tel={TEL}." in s and "[link]" not in s
    assert "Resposta à opção 1" in s


def test_resposta_do_dono_na_ativacao_nao_vai_para_a_ia_de_vendas(m, monkeypatch):
    import asyncio
    import dono as DONO
    vistas = []

    async def dono(tel, texto):
        vistas.append(texto)
        return True

    async def ia(*a):
        raise AssertionError("não deveria chamar a IA de vendas")
    monkeypatch.setattr(DONO, "mensagem_no_numero_da_aga", dono)
    monkeypatch.setattr(m, "chamar_claude", ia)
    monkeypatch.setattr(m, "DEBOUNCE_SEGUNDOS", 0)
    m.r.rpush(f"{m.FILA_PREFIX}{TEL}", "Não")
    m.r.set(f"{m.FILA_SEQ_PREFIX}{TEL}", 1)
    asyncio.run(m._responder_apos_espera(TEL, 1))
    assert vistas == ["Não"]
