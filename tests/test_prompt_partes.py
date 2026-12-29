"""Prompt em 3 partes (handoff do Francisco): Parte 1 global, Parte 3 por nicho, admin de nichos e texto do preço."""
import base64
import importlib

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

import clinicas as CL
import nichos as NI
from conftest import CLINICA


def test_sem_partes_o_prompt_continua_o_de_antes(conf):
    p = CL.montar_prompt(CLINICA, conf)
    assert p.startswith("Você é assistente da Clínica Sorriso")
    assert "=== COMO CONDUZIR A CONVERSA ===" in p and "PARTE 1" not in p


def test_parte1_troca_o_tom_e_parte3_troca_o_manual(conf):
    NI.salvar_parte1("Oi! Aqui é da {negócio}. Nunca ofereça nada gratuito.")
    p = CL.montar_prompt(CLINICA, conf)
    assert "Aqui é da Clínica Sorriso" in p and "{negócio}" not in p
    assert "como uma boa recepcionista" not in p          # tom antigo saiu
    assert "=== COMO CONDUZIR A CONVERSA ===" in p        # sem Parte 3, manual antigo fica
    n = NI.obter_nicho("dentistas")
    n["parte3"] = "MANUAL DENTISTAS"
    NI.salvar_nicho(n)
    p = CL.montar_prompt(CLINICA, conf)
    assert "MANUAL DENTISTAS" in p and "=== COMO CONDUZIR A CONVERSA ===" not in p
    # ficha, agenda e encaminhamento continuam
    assert "Rua das Flores" in p and "ver_horarios_livres" in p and "[ENCAMINHAR:" in p


def test_clinica_usa_a_parte3_do_proprio_nicho(conf):
    NI.salvar_nicho({"id": "oficinas", "nome": "oficinas", "parte3": "MANUAL OFICINA"})
    n = NI.obter_nicho("dentistas")
    n["parte3"] = "MANUAL DENTISTAS"
    NI.salvar_nicho(n)
    p = CL.montar_prompt({**CLINICA, "nicho": "oficinas"}, conf)
    assert "MANUAL OFICINA" in p and "MANUAL DENTISTAS" not in p


def test_parte2_vira_arquivo_de_nicho_e_vazio_nao_apaga(ambiente):
    ambiente.set("config:arquivo:nicho_dentistas", "script antigo")
    n = NI.obter_nicho("dentistas")
    assert n["parte2"] == "script antigo"                 # mostra o que ja existia
    n["parte2"] = ""
    NI.salvar_nicho(n)
    assert ambiente.get("config:arquivo:nicho_dentistas") == "script antigo"
    n["parte2"] = "PARTE 2 NOVA"
    NI.salvar_nicho(n)
    assert ambiente.get("config:arquivo:nicho_dentistas") == "PARTE 2 NOVA"
    assert NI.nicho_do_arquivo("nicho_dentistas")["id"] == "dentistas"


@pytest.fixture
def cli(monkeypatch, ambiente):
    monkeypatch.setenv("ADMIN_USER", "adm")
    monkeypatch.setenv("ADMIN_PASS", "senha")
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: ambiente)
    import main
    main = importlib.reload(main)
    monkeypatch.setattr(CL, "ADMIN_USER", "adm", raising=False)
    monkeypatch.setattr(CL, "ADMIN_PASS", "senha", raising=False)
    return main, TestClient(main.app, headers={"Authorization": "Basic " + base64.b64encode(b"adm:senha").decode()})


def test_admin_sobe_parte1_e_parte3_por_arquivo(cli):
    main, c = cli
    r = c.post("/admin/nichos/parte1", files={"parte1_arquivo": ("p1.txt", "TOM GERAL".encode(), "text/plain")},
               data={"parte1": "ignorado"})
    assert r.status_code == 200 and NI.obter_parte1() == "TOM GERAL"
    assert "TOM GERAL" in c.get("/admin/nichos").text
    r = c.post("/admin/nichos/dentistas", data={"nome": "dentistas", "cliente": "paciente", "ficticio": "Clínica AGA",
                                                "parte2": "FLUXO", "parte3": "colado"},
               files={"parte3_arquivo": ("p3.txt", "MANUAL".encode(), "text/plain")})
    assert r.status_code == 200
    n = NI.obter_nicho("dentistas")
    assert n["parte3"] == "MANUAL" and n["parte2"] == "FLUXO"
    assert c.get("/admin/nichos/dentistas/baixar/parte3").text == "MANUAL"
    assert TestClient(main.app).get("/admin/nichos").status_code == 401


def test_admin_cria_nicho_novo(cli):
    main, c = cli
    r = c.post("/admin/nichos/novo", data={"nome": "Oficinas Mecânicas"}, follow_redirects=False)
    assert r.headers["location"] == "/admin/nichos/oficinas_mecanicas"
    assert "oficinas_mecanicas" in [n["id"] for n in NI.listar_nichos()]


def test_texto_de_venda_fala_mensalidade_e_nao_consumo(cli):
    main, c = cli
    assert main.texto_preco() == "mensalidade de R$ 89, sem fidelidade"
    CL.R.set("cl:plano", '{"valor": "99.90"}')
    assert main.texto_preco() == "mensalidade de R$ 99,90, sem fidelidade"


def test_telas_do_admin_abrem(cli):
    main, c = cli
    assert c.get("/admin/nichos/dentistas").status_code == 200
    assert c.get("/admin/nichos/nao_existe").status_code == 404
    assert "/admin/nichos" in c.get("/admin/clinicas").text


def test_dentistas_ja_vem_com_os_arquivos_do_po():
    n = NI.obter_nicho("dentistas")
    assert len(n["perguntas_ativacao"].splitlines()) == 7 and "encaixado" in n["perguntas_ativacao"]
    import biblioteca as BIB
    assert len(BIB.modelos_do_nicho(n)) == 23
    n["biblioteca"] = "Atendem sábado? | Sim."                          # o que o admin salvar vale
    NI.salvar_nicho(n)
    assert len(BIB.modelos_do_nicho(NI.obter_nicho("dentistas"))) == 1


def test_parte1_salva_recebe_o_ajuste_de_15_12(ambiente):
    antigo = open("nichos_padrao/parte1.txt", encoding="utf-8").read().replace(
        "Tem fidelidade ou taxa de instalação? | Não. Só a mensalidade de R$ 89, sem fidelidade e sem taxa de instalação.",
        "Tem fidelidade? | Não.")
    NI.salvar_parte1(antigo)
    p = NI.obter_parte1()
    assert "Tem fidelidade ou taxa de instalação? | Não. Só a mensalidade de R$ 89" in p
    assert "Tem fidelidade? | Não." not in p and p == open("nichos_padrao/parte1.txt", encoding="utf-8").read().strip()
    assert ambiente.get(NI.CHAVE_PARTE1) == p


# ---------- dados da clínica de exemplo não vão para a clínica de verdade ----------
MANUAL = """## Regras do atendimento
Nunca indique remédio. "A consulta custa R$ 150."
## Clínica AGA: a ficha da demonstração
Clareamento | a partir de R$ 900
### Mais dados
Dr. Paulo
## As 50 perguntas, respondidas pela Clínica AGA
Atende Amil? | Atendemos sim
## Gatilhos de oportunidade
Família junto
## Modo demonstração
Oi! Aqui é da Clínica AGA."""


def test_capitulos_da_demonstracao_ficam_fora_da_clinica_de_verdade(conf):
    NI.salvar_parte1("TOM")
    n = NI.obter_nicho("dentistas")
    n["parte3"] = MANUAL
    NI.salvar_nicho(n)
    p = CL.montar_prompt(CLINICA, conf)
    assert "Nunca indique remédio" in p and "Família junto" in p
    for x in ("R$ 900", "Dr. Paulo", "Atendemos sim", "Clínica AGA"):
        assert x not in p
    assert p.index("FIM DA PARTE 3") < p.index("são só exemplos") < p.index("=== A CLÍNICA ===")
    assert NI.obter_nicho("dentistas")["parte3"] == MANUAL                 # o texto salvo não muda


def test_preco_que_nao_esta_na_ficha_e_barrado():
    ficha = "Primeiro preço: Avaliação R$ 150\nLimpeza 1.200 reais"
    assert not CL.preco_sem_origem("A avaliação custa R$ 150,00.", ficha, [])
    assert "R$ 900" in CL.preco_sem_origem("Clareamento a partir de R$ 900.", ficha, [])
    assert not CL.preco_sem_origem("R$ 300? Vou confirmar.", ficha, [{"role": "user", "content": "é R$ 300 mesmo?"}])


def test_clinica_sem_horario_cadastrado_nao_inventa_dia():
    vazia = {"profissionais": []}
    for fala in ("Sim, a gente atende no sábado.", "Não abrimos no domingo.", "A clínica funciona das 8h às 18h."):
        assert CL.horario_sem_cadastro(fala, vazia), fala
    for fala in ("Vou confirmar com a equipe se a gente atende no sábado.", "Qual dia fica melhor, sexta ou sábado?",
                 "Oi! Como posso ajudar?"):
        assert not CL.horario_sem_cadastro(fala, vazia), fala
    assert not CL.horario_sem_cadastro("Sim, a gente atende no sábado.", {**vazia, "funcionamento": "Sáb 8h às 12h"})
    assert not CL.horario_sem_cadastro("Sim, a gente atende no sábado.", {**vazia, "extra": "Sábado só com hora marcada"})
    p = []
    CL._ficha_e_regras(p, {"slug": "x"}, vazia, "X", False)
    assert any("Funcionamento: não cadastrado" in linha for linha in p)


def test_demonstracao_tem_lugar_proprio_e_nunca_vai_para_a_clinica(conf):
    NI.salvar_parte1("TOM")
    n = NI.obter_nicho("dentistas")
    n.update(parte3="## Parte 3: Demonstração à parte\nA consulta custa {valor da ficha}.", parte3_demo="## Ficha\nClareamento R$ 900")
    NI.salvar_nicho(n)
    p = CL.montar_prompt(CLINICA, conf)
    assert "Demonstração à parte" in p                 # com o campo próprio, o manual vai inteiro, sem filtro por título
    assert "R$ 900" not in p and "{valor da ficha}, escreva o preço" in p


def test_campo_entre_chaves_nao_sai_para_o_paciente():
    assert "{valor da ficha}" in CL.campo_sem_preencher("A consulta custa {valor da ficha}.")
    assert CL.campo_sem_preencher("A consulta custa R$ valor não cadastrado.")
    assert CL.campo_sem_preencher("A consulta custa o valor que a clínica informar.")
    assert not CL.campo_sem_preencher("A consulta custa R$ 150.")


def test_sem_preco_cadastrado_o_assistente_e_avisado(conf):
    NI.salvar_parte1("TOM")
    n = NI.obter_nicho("dentistas")
    n.update(parte3="A consulta custa {valor da ficha}.", parte3_demo="x")
    NI.salvar_nicho(n)
    assert "Preço: nenhum cadastrado" in CL.montar_prompt(CLINICA, {**conf, "primeiro_preco": "", "extra": ""})
    assert "Preço: nenhum cadastrado" not in CL.montar_prompt(CLINICA, {**conf, "primeiro_preco": "Consulta R$ 200"})


def test_oferta_pode_perguntar_se_reserva_e_sem_horario_nao(conf):
    ok = "Tenho quinta 26/11 às 17h30. Posso reservar?"
    assert not any("licença" in x for x in CL.revisar_resposta(ok, conf=conf)[1])
    assert any("licença" in x for x in CL.revisar_resposta("Posso marcar para você?", conf=conf)[1])
    assert any("licença" in x for x in CL.revisar_resposta("Tenho às 17h30. Posso verificar outro dia?", conf=conf)[1])
    ok = "Consulta cancelada. Quer que eu já deixe outro dia reservado?"
    assert not any("licença" in x for x in CL.revisar_resposta(ok, conf=conf)[1])


def test_para_marcar_precisa_do_nome_completo_pedido_uma_vez():
    so_marcos = {"nome": "Marcos", "horario": "17h"}
    assert CL.nome_completo(so_marcos, [{"role": "user", "content": "Sou o Marcos"}])["nome"] is None
    pediu = [{"role": "assistant", "content": "Me passa seu nome completo?"}, {"role": "user", "content": "Marcos"}]
    assert CL.nome_completo(so_marcos, pediu)["nome"] == "Marcos"          # não insiste
    assert CL.nome_completo({"nome": "Marcos Lima"}, [])["nome"] == "Marcos Lima"


def test_cancelamento_feito_e_contado_ao_paciente():
    ctx = {"mudancas": [{"acao": "cancelada", "antes": "quinta às 14h"}]}
    assert "não diz isso" in CL.cancelou_sem_avisar("Tenho amanhã às 14h. Qual prefere?", ctx)
    assert not CL.cancelou_sem_avisar("Cancelado. Quer outro dia?", ctx)
    assert not CL.cancelou_sem_avisar("Oi!", {})


def test_horario_que_nao_veio_da_agenda_e_apontado(conf, monkeypatch):
    monkeypatch.setattr(CL.AG, "profs_com_agenda", lambda c: [{"id": "x"}])
    f = lambda txt, agenda=(), msgs=(), marcadas=(): CL.ofereceu_sem_consultar(txt, list(agenda), list(msgs), "Seg a sex 8h às 18h", set(marcadas), conf)
    assert "sem olhar a agenda" in f("Tenho quinta 26/11 às 16h. Qual prefere?")
    assert not f("Tenho quinta 26/11 às 16h.", agenda=["ver_horarios_livres({}) -> 16:00"])
    assert not f("Pronto, às 16h.", msgs=[{"role": "user", "content": "pode ser às 16h"}])
    assert not f("Sua consulta das 14h foi cancelada.", marcadas=[(14, 0)])
    assert not f("Atendemos das 8h às 18h.")


def test_particular_nao_entra_na_lista_de_convenios(conf):
    p = CL.montar_prompt(CLINICA, {**conf, "convenios": "Unimed Odonto e particular"})
    assert "Convênios aceitos pela clínica: Unimed Odonto. Também atende particular" in p
    assert "Convênios aceitos pela clínica: Amil, Unimed\n" in CL.montar_prompt(CLINICA, {**conf, "convenios": "Amil, Unimed"})


def test_nao_pergunta_se_e_particular_nem_manda_pedido_sem_nome():
    f = "Qual é o seu nome completo, e você tem convênio ou é particular?"
    assert "não é condição" in CL.perguntou_pagamento(f, [{"role": "user", "content": "quinta às 9h"}])
    assert not CL.perguntou_pagamento(f, [{"role": "user", "content": "atende convênio?"}])
    assert not CL.perguntou_pagamento("O Dr. Fabio atende só particular. Qual prefere?", [])
    assert CL.perguntou_pagamento("Qual é o seu nome completo? Se for particular, é só me dizer.", [])
    linha = "[AGENDAMENTO: a informar | limpeza | quinta 9h | - | -]"
    sem = {"estado": {"horario": "9h", "nome": None}}
    assert CL.pedido_sem_nome("Me passa seu nome completo?\n" + linha, sem) == ("Me passa seu nome completo?", "")
    texto, problema = CL.pedido_sem_nome("Perfeito, vou passar o pedido.\n" + linha, sem)
    assert "AGENDAMENTO" not in texto and "falta o nome completo" in problema
    com = {"estado": {"horario": "9h", "nome": "Marcos Lima"}}
    assert CL.pedido_sem_nome("Certo.\n" + linha, com) == ("Certo.\n" + linha, "") == CL.pedido_sem_nome("Certo.\n" + linha, {})


def test_no_maximo_dois_horarios():
    n = lambda txt, **k: [x for x in CL.revisar_resposta(txt, **k)[1] if "horários" in x]
    assert n("Tenho segunda 28/12 às 8h ou às 17h30, e terça 29/12 às 9h. Qual prefere?")
    assert n("Tenho terça 24/11 às 14h ou 17h, ou quinta 26/11 às 14h. Qual prefere?")          # 14h em dois dias são duas ofertas
    assert not n("Tenho quinta 26/11 às 14h ou 17h. Qual prefere?")
    assert not n("A gente atende das 8h às 18h. Tenho quinta 26/11 às 14h ou 17h. Qual prefere?")
    assert not n("Às 15h não tenho. Tenho quinta 26/11 às 14h ou 17h. Qual prefere?", ja_marcadas={(15, 0)})


def test_profissional_pedido_em_dia_que_nao_atende(conf):
    msgs = lambda t: [{"role": "user", "content": t}]
    e = {"profissional": "Dr. Fabio", "quando": "quarta de manhã"}
    x = CL.dia_sem_atender(e, conf, msgs("Quero marcar com o Dr. Fabio na quarta de manhã"))
    assert x["nome"] == "Dr. Fabio" and x["dias"] == ["quarta"]
    assert "não diz que" in CL.nao_disse_que_nao_atende("Tenho quinta 26/11 às 14h. Posso reservar?", {"dia_sem_atender": x})
    assert not CL.nao_disse_que_nao_atende("O Dr. Fabio não atende na quarta. Tenho quinta 26/11 às 14h.", {"dia_sem_atender": x})
    assert not CL.dia_sem_atender({**e, "quando": "quinta"}, conf, msgs("quinta com o Dr. Fabio"))
    assert not CL.dia_sem_atender({**e, "profissional": "Dra. Ana"}, conf, msgs("quarta com a Dra. Ana"))
    assert not CL.dia_sem_atender(e, conf, msgs("às 14h"))                    # já foi avisado, a conversa seguiu
    assert not CL.dia_sem_atender({}, conf, [])


def test_painel_avisa_o_que_falta_na_ativacao(conf):
    vazia = {"profissionais": []}
    assert CL.falta_na_ficha(vazia)[0] == "o preço da consulta" and len(CL.falta_na_ficha(vazia)) == 5
    cheia = {"primeiro_preco": "R$ 200", "endereco": "Rua A", "funcionamento": "Seg a sex", "condicao": "Não", "pagamento": "Pix"}
    assert CL.falta_na_ficha(cheia) == []
    CL.salvar_conf("clinica-faixa", {**CL.obter_conf("clinica-faixa"), **cheia, "primeiro_preco": ""})
    h = CL.html_faixa_ativacao({"slug": "clinica-faixa"})
    assert "o preço da consulta" in h and "faixa erro" in h and "/painel/configuracoes" in h
    CL.salvar_conf("clinica-faixa", {**CL.obter_conf("clinica-faixa"), **cheia})
    assert CL.html_faixa_ativacao({"slug": "clinica-faixa"}) == ""


def test_dia_pedido_e_feriado(conf, relogio):
    import datetime as dt
    relogio.ajustar(dt.datetime(2026, 12, 20, 13, 0, tzinfo=dt.timezone.utc))
    oferta = "Segunda, 28/12, às 8h ou às 17h30, com a Dra. Ana. Qual você prefere?"
    for pedido in ("Tem horário dia 25 de dezembro?", "Tem horário 25/12?"):
        assert "feriado" in CL.feriado_sem_avisar(pedido, oferta, conf)
        assert not CL.feriado_sem_avisar(pedido, "Dia 25 é feriado. " + oferta, conf)
        assert not CL.feriado_sem_avisar(pedido, oferta, {**conf, "atende_feriados": "1"})
    assert not CL.feriado_sem_avisar("Tem horário 28/12?", oferta, conf)
    for pedido in ("Tem horário dia 25?", "Tem sexta de manhã?"):              # 25/12/2026 é sexta
        assert "feriado" in CL.feriado_sem_avisar(pedido, "Nesse dia a gente não atende. " + oferta, conf)
    assert not CL.feriado_sem_avisar("Sexta não posso", oferta, conf)
    assert not CL.feriado_sem_avisar("Tem horário quinta?", oferta, conf)
    dom = {"id": "x", "nome": "Dra. Ana", "semana": {}}
    assert "feriado" in CL.AG.motivo_sem_horario("s", conf, dom, dt.date(2026, 12, 25))      # feriado vem antes de "não atende"


def test_so_feriado_e_dia_sem_atender_sao_explicados(conf):
    r = CL.REGRA_DIA_SEM_HORARIO
    assert "diga só que nesse dia não tem horário" in r and "não pediu" in r
    p = CL.montar_prompt(CLINICA, conf)
    assert r in p and "14h ou 15h com a Dra. Ana, ou 16h" not in p


def test_data_entre_parenteses_e_corrigida_sem_reescrever():
    import datetime as dt
    txt, probs = CL.revisar_resposta("Não tem horário na quinta (26/11). Na segunda, 30/11, ele tem 14h. Pode ser?", dt.date(2026, 11, 23))
    assert "quinta 26/11." in txt and not any("parênteses" in x for x in probs)


def test_nao_conta_que_a_agenda_esta_cheia():
    for r in ("Nesta quinta, 26/11, a agenda está cheia. Tenho segunda às 14h.", "Quinta está tudo ocupado.", "O Dr. Fabio está com a agenda lotada."):
        assert "nesse dia não tem horário" in CL.contou_o_motivo(r)
    for r in ("Nesse dia não tem horário. Tenho segunda 30/11 às 14h.", "Dia 25 é feriado. Tenho dia 26 às 9h.", "O Dr. Fabio não atende na quarta."):
        assert not CL.contou_o_motivo(r)


def test_nao_cita_outra_data_com_vaga_alem_dos_dois_horarios():
    import datetime as dt
    hoje = dt.date(2026, 11, 23)
    def cita(r): return any("outra data com vaga" in p for p in CL.revisar_resposta(r, hoje)[1])
    for r in ("Nesta quinta, 26/11, o Dr. Fabio não tem horário livre. A próxima quinta com vaga é 03/12, mas também há horário na "
              "segunda 30/11. Tenho segunda 30/11 às 14h ou às 17h com o Dr. Fabio. Qual prefere?",
              "Quinta 26/11 não tem horário e a próxima quinta com vaga é a 03/12, mas o mais cedo é segunda 30/11 às 14h ou às 17h. Qual prefere?",
              "Tenho segunda 30/11 às 14h ou às 17h. Também tenho terça 01/12. Qual prefere?"):
        assert cita(r), r
    for r in ("Quinta 26/11 não tem horário. Tenho segunda 30/11 às 14h ou às 17h com o Dr. Fabio. Qual prefere?",
              "Tenho segunda 30/11 às 14h ou terça 01/12 às 17h. Qual prefere?",
              "Dia 25/12 é feriado. Tenho sábado 26/12 às 9h ou às 14h. Posso reservar?",
              "Sua consulta de quinta 26/11 pode mudar. Tenho sexta 27/11 às 9h ou às 10h. Qual prefere?",
              "Marcado: segunda 30/11 às 14h com o Dr. Fabio."):
        assert not cita(r), r
