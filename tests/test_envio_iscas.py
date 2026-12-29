"""Envio das iscas: fila, limite por dia, intervalo sorteado, horário do lead, pausa e saída da lista. Nada sai de verdade."""
import asyncio
import json
from datetime import date, datetime, timedelta

import pytest

import envio_iscas as EI
from test_funil import m, ADMIN, TEL, _chega, _cliente, _importar, _isca  # noqa: F401  (fixture m)

HORARIO = "seg a sex 09:00–12:00, 14:00–18:00 | sáb 09:00–15:00 | dom fechado"
SEG_10H = datetime(2026, 11, 23, 10, 0)


def _leads(m, n, **extra):
    tels = []
    for i in range(n):
        tel = f"55119900000{i:02d}"
        assert m.adicionar_lead(f"Lead {i}", tel, "dentista", extra) == "ok"
        tels.append(tel)
    return tels


def _rodada(m, passou_intervalo=True):
    if passou_intervalo:
        m.r.delete(EI.VEZ_KEY)
    return asyncio.run(m._enviar_proxima_isca())


def _fluxo(m, **kw):
    chave, fl = m.obter_flow(TEL)
    fl.update(kw)
    m.salvar_flow(chave, fl)


# ---------- fila, limite e intervalo ----------
def test_segundo_clique_espera_o_intervalo(m):
    a, b = _leads(m, 2)
    _isca(m, a)
    _isca(m, b)
    assert [t for t, _ in m.enviados] == [a] and EI.fila() == [b]
    assert 5 * 60 - 5 <= EI.segundos_ate_a_vez() <= 15 * 60
    assert _rodada(m, passou_intervalo=False) is None
    assert _rodada(m) == b and EI.fila() == []
    assert m.obter_lead(b)["status"] == "enviado" and m.obter_flow(b)[1]["fase"] == "isca"


def test_intervalo_varia(m):
    vistos = set()
    for _ in range(20):
        m.r.delete(EI.VEZ_KEY)
        assert EI.pegar_vez() and not EI.pegar_vez()
        vistos.add(EI.segundos_ate_a_vez() // 30)
    assert len(vistos) > 3


def test_dez_por_dia_e_muda_para_vinte_no_painel(m, monkeypatch):
    monkeypatch.setattr(m, "agora_brasilia", lambda: SEG_10H)
    for t in _leads(m, 25):
        _isca(m, t)
    for _ in range(30):
        _rodada(m)
    assert len(m.enviados) == 10 and len(EI.fila()) == 15
    _cliente(m).post("/admin/leads/envio", data={"limite_dia": 20, "min_minutos": 5, "max_minutos": 15},
                     auth=ADMIN, follow_redirects=False)
    for _ in range(30):
        _rodada(m)
    assert len(m.enviados) == 20
    monkeypatch.setattr(m, "agora_brasilia", lambda: SEG_10H + timedelta(days=1))
    assert _rodada(m) and len(m.enviados) == 21                       # dia novo, conta nova


def test_config_nao_aceita_intervalo_fixo_nem_exagero(m):
    c = EI.salvar_config(900, 0, 0)
    assert c == {"limite_dia": EI.LIMITE_MAXIMO, "min_minutos": 2, "max_minutos": 4}


def test_quem_escreveu_ou_foi_bloqueado_sai_da_fila(m):
    a, b = _leads(m, 2)
    for t in (a, b):
        EI.entrar_na_fila(t, 1)
    m.processar_retorno_lead(a)
    m.bloquear_contato(b, "teste")
    assert _rodada(m) is None and m.enviados == [] and EI.fila() == []


def test_falha_pausa_avisa_e_nao_tenta_de_novo(m, monkeypatch):
    avisos = []

    async def falha(tel, msg):
        return False

    async def avisar(texto, assunto):
        avisos.append(assunto)
    monkeypatch.setattr(m, "enviar_whatsapp", falha)
    monkeypatch.setattr(m, "_avisar_equipe", avisar)
    a, b = _leads(m, 2)
    _isca(m, a)
    assert EI.pausa() and avisos == ["Iscas pausadas"]
    assert m.obter_lead(a)["status"] == "pendente" and a not in EI.fila()
    _isca(m, b)
    assert _rodada(m) is None and EI.fila() == [b] and len(avisos) == 1


def test_painel_mostra_pausa_retoma_e_tira_da_fila(m):
    a, b = _leads(m, 2)
    c = _cliente(m)
    c.post("/admin/leads/envio/pausar", auth=ADMIN, follow_redirects=False)
    _isca(m, a)
    _isca(m, b)
    html = c.get("/admin/leads", auth=ADMIN).text
    assert m.enviados == [] and "Hoje: 0 de 10" in html and "Retomar envios" in html and html.count("Tirar da fila") == 2
    c.post(f"/admin/leads/fila/tirar/{a}", auth=ADMIN, follow_redirects=False)
    c.post("/admin/leads/envio/retomar", auth=ADMIN, follow_redirects=False)
    assert _rodada(m) == b


# ---------- horário ----------
@pytest.mark.parametrize("texto,dia,hora,ok", [
    (HORARIO, 0, "09:00", True), (HORARIO, 0, "12:30", False), (HORARIO, 4, "17:59", True), (HORARIO, 4, "18:00", False),
    (HORARIO, 5, "10:00", True), (HORARIO, 6, "10:00", False),
    ("dom fechado | seg a sex 08:00–18:00", 6, "10:00", False),
    ("segunda-feira: 08:00–18:00; quarta-feira: 13h às 17h30", 2, "17:20", True),
    ("segunda-feira: 08:00–18:00; quarta-feira: 13h às 17h30", 1, "10:00", False),
    ("seg, qua e sex 8h-12h, ter e qui 14h-18h", 3, "15:00", True), ("seg, qua e sex 8h-12h, ter e qui 14h-18h", 3, "9:00", False),
    ("todos os dias 24 horas", 6, "03:00", True), ("", 0, "10:00", True), ("meu horario", 0, "10:00", True),
])
def test_horario_do_lead(texto, dia, hora, ok):
    h, mi = map(int, hora.split(":"))
    assert EI.aberto(texto, datetime(2026, 11, 23 + dia, h, mi)) is ok


def test_lead_fechado_no_almoco_espera_e_o_proximo_passa(m, monkeypatch):
    monkeypatch.setattr(m, "agora_brasilia", lambda: SEG_10H.replace(hour=13))
    a = _leads(m, 1, horario=HORARIO)[0]
    _importar(m)                                                       # sem horário conhecido
    _isca(m, a)
    _isca(m, TEL)
    assert [t for t, _ in m.enviados] == [TEL] and EI.fila() == [a]
    monkeypatch.setattr(m, "agora_brasilia", lambda: SEG_10H.replace(hour=14))
    assert _rodada(m) == a


@pytest.mark.parametrize("quando,ok", [(datetime(2026, 11, 23, 10), True), (datetime(2026, 11, 23, 7, 59), False),
                                       (datetime(2026, 11, 23, 19), False), (datetime(2026, 11, 28, 10), False),
                                       (datetime(2027, 1, 1, 10), False)])   # sábado e feriado
def test_so_em_horario_comercial(m, monkeypatch, quando, ok):
    monkeypatch.undo()
    monkeypatch.setattr(m, "agora_brasilia", lambda: quando)
    assert m.horario_comercial() is ok


def test_toques_acumulados_nao_saem_em_sequencia(m, monkeypatch):
    async def sem_espera(_):
        pass
    tels = _leads(m, 3)
    for t in tels:
        m.r.delete(EI.VEZ_KEY)
        _isca(m, t)
        chave, fl = m.obter_flow(t)
        fl["enviado_em"] = "2026-01-01T00:00:00"
        m.salvar_flow(chave, fl)
    monkeypatch.setattr(m.asyncio, "sleep", sem_espera)
    m.enviados.clear()
    m.r.delete(EI.VEZ_KEY)
    asyncio.run(m._verificar_toques())
    asyncio.run(m._verificar_toques())
    assert len({t for t, _ in m.enviados}) == 1
    EI.pausar("teste")
    m.r.delete(EI.VEZ_KEY)
    asyncio.run(m._verificar_toques())
    assert len({t for t, _ in m.enviados}) == 1


# ---------- saída da lista ----------
@pytest.mark.parametrize("texto", ["Não, obrigado", "não obrigada!", "Boa tarde. Não, muito obrigado", "Não, obrigado, já temos",
                                   "não tenho interesse", "Não temos interesse, obrigada", "pare", "Pare, por favor", "sair",
                                   "me tira da lista", "Me tire dessa lista por favor", "quero sair da lista",
                                   "não quero", "Oi\npare", "Não\nnão tenho interesse", "não estou interessado"])
def test_na_isca_toda_forma_de_recusa_bloqueia(m, texto):
    _importar(m)
    _isca(m)
    m.enviados.clear()
    _chega(m, texto)
    assert m.esta_bloqueado(TEL) and m.enviados == [(TEL, m.MSG_NAO_QUERO)]


@pytest.mark.parametrize("texto", ["Não", "Não fazemos", "Para já", "para\nquinta", "Obrigado", "me tira da lista de espera",
                                   "Não, obrigado eu! Fazemos sim", "não precisa parar", "pode sair por 450",
                                   "Não quero te passar errado, vou confirmar"])
def test_frases_parecidas_nao_sao_saida(m, texto):
    assert not m.eh_nao_quero(texto)


def _na_demo(m, monkeypatch, **kw):
    async def ia(tel, texto):
        return "resposta da clínica"
    _importar(m)
    _isca(m)
    m.processar_retorno_lead(TEL)
    monkeypatch.setattr(m, "chamar_claude", ia)
    _fluxo(m, **{"fase": "demo", "trocas": 1, "nutricao": 0, **kw})


@pytest.mark.parametrize("texto", ["Não, obrigado", "não quero", "não tenho interesse em clareamento, quero limpeza"])
def test_paciente_na_demonstracao_nao_e_bloqueado_mas_nao_recebe_lembrete(m, monkeypatch, texto):
    _na_demo(m, monkeypatch)
    _chega(m, texto)
    assert not m.esta_bloqueado(TEL) and m.enviados[-1][1] == "resposta da clínica"
    fl = m.obter_flow(TEL)[1]
    assert m.proxima_nutricao(TEL, fl, datetime.now() + timedelta(days=4)) is None
    _chega(m, "e quanto custa a limpeza?")                             # continuou a conversa: lembrete volta a valer
    assert m.proxima_nutricao(TEL, m.obter_flow(TEL)[1], datetime.now() + timedelta(days=4))


@pytest.mark.parametrize("texto", ["pare", "sair", "me tira da lista", "não tenho interesse", "Não tenho interesse no momento"])
def test_pedido_claro_bloqueia_mesmo_na_demonstracao(m, monkeypatch, texto):
    _na_demo(m, monkeypatch)
    _chega(m, texto)
    assert m.esta_bloqueado(TEL)


@pytest.mark.parametrize("estado,bloqueia", [
    ({"trocas": 0}, True),                        # acabou de saber que era demonstração
    ({"trocas": 2, "nutricao": 1}, True),         # respondeu ao lembrete
    ({"fase": "fim"}, False),                     # "qual a sua próxima dúvida?"
])
def test_nao_obrigado_depende_do_momento(m, monkeypatch, estado, bloqueia):
    _na_demo(m, monkeypatch, **estado)
    _chega(m, "não, obrigado")
    assert m.esta_bloqueado(TEL) is bloqueia


def test_quem_ja_pagou_nao_e_bloqueado_por_nao_obrigado(m, monkeypatch):
    _na_demo(m, monkeypatch, trocas=0)
    m.mudar_status(TEL, "pagou", forcar=True)
    _chega(m, "não, obrigado")
    assert not m.esta_bloqueado(TEL)
    _chega(m, "me tira da lista")
    assert m.esta_bloqueado(TEL)
