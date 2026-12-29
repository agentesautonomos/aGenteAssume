"""Prospecção com os textos da Parte 2: conversão em 2 opções, "Quer continuar?" e nutrição D+3, D+7, áudio do CEO."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from test_funil import m, _importar, _isca, _chega, TEL  # noqa: F401  (fixture m)


def _fl(m):
    return json.loads(m.r.get(f"{m.FLOW_PREFIX}{TEL}"))


def _mudar(m, **kw):
    fl = _fl(m)
    fl.update(kw)
    m.r.set(f"{m.FLOW_PREFIX}{TEL}", json.dumps(fl))


def test_textos_da_parte_2(m):
    assert "😉" in m.PITCH_PADRAO and "3." not in m.PITCH_PADRAO and "2. Tenho uma dúvida" in m.PITCH_PADRAO
    assert m.FECHO_DEMO.endswith("Vou responder como a Clínica AGA, com dados de exemplo.")
    assert m.PERGUNTAS_EXTRAS[0] == "Dói fazer o clareamento?"
    assert m.DEMO_TROCAS == 3


def test_saudacao_da_hora(m, monkeypatch):
    monkeypatch.setattr(m, "agora_brasilia", lambda: datetime(2026, 11, 23, 9, 0))
    assert m._saudar("Oi, boa tarde! Fazemos sim").startswith("Oi, bom dia!")
    assert m.montar_oi_texto({"nome": ""}).startswith("Oi, bom dia!")


def test_nutricao_segue_a_ordem_e_respeita_um_por_dia(m, monkeypatch):
    _importar(m)
    _isca(m)
    monkeypatch.setattr(m, "horario_comercial", lambda: True)
    _chega(m, "Fazemos sim, custa 800")                       # rapido -> extras
    base = datetime.now()
    _mudar(m, fase="demo", ultima_lead=base.isoformat(), nutricao=0)
    fl = _fl(m)
    assert m.proxima_nutricao(TEL, fl, base + timedelta(hours=20)) is None
    etapa, msg = m.proxima_nutricao(TEL, fl, base + timedelta(days=1, hours=1))
    assert etapa == 1 and "A demonstração ficou no meio" in msg
    fl.update(nutricao=1, nutricao_em=(base + timedelta(days=1)).isoformat())
    assert m.proxima_nutricao(TEL, fl, base + timedelta(days=1, hours=5)) is None      # mesmo dia
    etapa, msg = m.proxima_nutricao(TEL, fl, base + timedelta(days=3, hours=1))
    assert etapa == 2 and msg == m.NUTRICAO_D3
    fl.update(nutricao=2, nutricao_em=(base + timedelta(days=3)).isoformat())
    etapa, msg = m.proxima_nutricao(TEL, fl, base + timedelta(days=7, hours=1))
    assert etapa == 3 and "responde SAIR" in msg
    fl.update(nutricao=3, nutricao_em=(base + timedelta(days=7)).isoformat())
    assert m.proxima_nutricao(TEL, fl, base + timedelta(days=8, hours=1)) == (4, "")


def test_nutricao_envia_e_nao_repete(m, monkeypatch):
    _importar(m)
    _isca(m)
    monkeypatch.setattr(m, "horario_comercial", lambda: True)
    _mudar(m, fase="demo", ultima_lead=(datetime.now() - timedelta(days=2)).isoformat(), nutricao=0)
    m.r.delete(m.EI.VEZ_KEY)                                          # passou o intervalo depois da isca
    antes = len(m.enviados)
    asyncio.run(m._verificar_nutricao())
    m.r.delete(m.EI.VEZ_KEY)
    asyncio.run(m._verificar_nutricao())
    assert len(m.enviados) == antes + 1 and "Clínica AGA está esperando" in m.enviados[-1][1]


def test_nutricao_pula_quem_disse_sair(m, monkeypatch):
    _importar(m)
    _isca(m)
    monkeypatch.setattr(m, "horario_comercial", lambda: True)
    _chega(m, "SAIR")
    _mudar(m, fase="demo", ultima_lead=(datetime.now() - timedelta(days=2)).isoformat(), nutricao=0) \
        if m.r.get(f"{m.FLOW_PREFIX}{TEL}") else None
    antes = len(m.enviados)
    asyncio.run(m._verificar_nutricao())
    assert len(m.enviados) == antes


def test_quem_responde_volta_para_o_comeco(m):
    _importar(m)
    _isca(m)
    _mudar(m, fase="demo", nutricao=2, nutricao_em="2026-01-01T10:00:00")
    m.marcar_lead_falou(TEL)
    fl = _fl(m)
    assert fl["nutricao"] == 0 and "nutricao_em" not in fl and fl["ultima_lead"]


def test_conversao_so_quando_o_bot_marca(m):
    assert m.pitch_final_se_acabou(TEL, "Ótimo, qual o horário?") == ""
    assert m.pitch_final_se_acabou(TEL, "Essa foi a Clínica AGA atendendo. [CONVERSAO]").startswith("É isso que seu paciente")
    assert m.pitch_final_se_acabou(TEL, "[CONVERSAO]") == ""            # uma vez so


def test_isca_e_textos_vem_do_nicho_do_lead(m, monkeypatch):
    import nichos as NI
    monkeypatch.setattr(NI, "R", m.r)
    NI.salvar_nicho({"id": "oficinas", "nome": "oficinas", "cliente": "cliente", "ficticio": "AGA Auto Center",
                     "parte2": "Roteiro das oficinas", "isca": "Oi, boa tarde! Vocês alinham e balanceiam? Quanto sai?",
                     "perguntas_extras": "Demora quanto?\nAceita Pix?", "resposta_isca": "Oi, boa tarde! Fazemos sim."})
    lead = dict(__import__("test_funil").LEAD, nicho="oficina mecânica", telefone="11 99835-1187")
    _importar(m, lead)
    monkeypatch.setattr(m, "horario_comercial", lambda: True)
    _isca(m)
    fl = _fl(m)
    assert fl["nicho"] == "oficinas" and "alinham" in fl["isca_texto"]
    _chega(m, "Fazemos sim")                                   # rapido -> primeira pergunta extra do nicho
    assert m.enviados[-1][1] == "Demora quanto?"
    msgs = m.msgs_ramo_lento(900, _fl(m))
    assert "Fazemos sim." in msgs[2] and "paciente" not in " ".join(msgs) and "AGA Auto Center" in msgs[3]


def test_lead_sem_nicho_cadastrado_fica_com_dentistas(m):
    assert m.nicho_do_lead({"nicho_texto": "advogado"}) == "dentistas"
    assert "clareamento" in m.obter_oi_texto(None)
    assert "Clínica AGA" in m.msgs_toque({})[3]
