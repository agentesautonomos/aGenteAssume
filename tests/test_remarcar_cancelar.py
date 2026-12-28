"""O assistente remarca e cancela sozinho, so consultas do proprio paciente e respeitando a antecedencia."""
import re
from datetime import date

import agenda as AG
import clinicas as CL
from conftest import SLUG

TEL = "5511999990000"


def ctx_de(conf, tel=TEL):
    return {"slug": SLUG, "conf": conf, "tel": tel, "sim": False, "reservas": []}


def marcar(conf, dia="2026-11-26", hora="09:00", tel=TEL):
    ok, it = AG.reservar(SLUG, conf, AG.achar_prof(conf, "ana1"), date.fromisoformat(dia), hora,
                         {"paciente": "João", "tel": tel})
    assert ok, it
    return it


def test_lista_traz_o_codigo_e_a_data_escrita(conf):
    it = marcar(conf)
    r = CL.executar_ferramenta("consultas_do_paciente", {}, ctx_de(conf))
    assert it["id"] in r and "quinta 26/11 às 9h" in r and "Dra. Ana" in r


def test_remarca_libera_o_horario_antigo_e_registra(conf):
    it = marcar(conf)
    ctx = ctx_de(conf)
    r = CL.executar_ferramenta("remarcar_consulta", {"consulta": it["id"], "profissional": "Dra. Ana Souza",
                                                     "data": "2026-11-27", "hora": "10:00"}, ctx)
    assert "remarcada" in r and "sexta 27/11 às 10h" in r
    assert "09:00" in AG.livres_no_dia(SLUG, conf, AG.achar_prof(conf, "ana1"), date(2026, 11, 26))
    assert AG.obter(SLUG, it["id"])["data"] == "2026-11-27"
    assert ctx["mudancas"][0]["acao"] == "remarcada"


def test_cancela_e_registra(conf):
    it = marcar(conf)
    ctx = ctx_de(conf)
    r = CL.executar_ferramenta("cancelar_consulta", {"consulta": it["id"], "motivo": "viagem"}, ctx)
    assert "cancelada" in r
    assert AG.obter(SLUG, it["id"])["status"] == "cancelada"
    assert ctx["mudancas"][0]["acao"] == "cancelada" and "viagem" in CL.aviso_mudanca(ctx["mudancas"][0], TEL)


def test_nao_mexe_em_consulta_de_outro_paciente(conf):
    it = marcar(conf, tel="5511888880000")
    r = CL.executar_ferramenta("cancelar_consulta", {"consulta": it["id"]}, ctx_de(conf))
    assert "não encontrada" in r and AG.obter(SLUG, it["id"])["status"] == "marcada"


def test_em_cima_da_hora_passa_para_a_equipe(conf):
    it = marcar(conf, dia="2026-11-24", hora="09:00")     # agora e segunda 10:00: faltam 23h
    r = CL.executar_ferramenta("cancelar_consulta", {"consulta": it["id"]}, ctx_de(conf))
    assert "Não alterado" in r and "24 horas" in r and "ENCAMINHAR" in r
    assert AG.obter(SLUG, it["id"])["status"] == "marcada"


def test_antecedencia_configuravel(conf):
    conf["ag_antecedencia_mudar_h"] = "12"
    it = marcar(conf, dia="2026-11-24", hora="09:00")
    r = CL.executar_ferramenta("cancelar_consulta", {"consulta": it["id"]}, ctx_de(conf))
    assert "cancelada" in r


def test_remarcar_para_horario_ocupado_sugere_outros(conf):
    it = marcar(conf)
    marcar(conf, dia="2026-11-27", hora="10:00", tel="5511777770000")
    r = CL.executar_ferramenta("remarcar_consulta", {"consulta": it["id"], "profissional": "Dra. Ana Souza",
                                                     "data": "2026-11-27", "hora": "10:00"}, ctx_de(conf))
    assert r.startswith("Não remarcado") and "Livres perto disso" in r
    assert AG.obter(SLUG, it["id"])["data"] == "2026-11-26"


def test_contagem_no_painel(conf):
    CL.contar(SLUG, "remarcacoes")
    CL.contar(SLUG, "cancelamentos", 2)
    e = CL.estatisticas(SLUG, 7)
    assert e["remarcacoes"] == 1 and e["cancelamentos"] == 2


def test_prompt_ensina_a_remarcar_e_a_regra_de_antecedencia(conf):
    p = CL.montar_prompt({"slug": SLUG, "nome": "Clínica"}, conf)
    assert "remarcar_consulta" in p and "24 horas antes" in p
    assert "Remarcar ou cancelar consulta: passe para a equipe" not in p


def test_horario_da_consulta_atual_nao_conta_como_oferta(conf):
    marcar(conf)   # quinta 26/11 9h
    t = "Sua consulta é quinta 26/11 às 9h. Na sexta 27/11 tenho 8h, 10h ou 11h30. Qual prefere?"
    _, p = CL.revisar_resposta(t, ja_marcadas=CL._horas_ja_marcadas(ctx_de(conf), []))
    assert not any("horários" in x for x in p)
    _, p = CL.revisar_resposta(t)
    assert any("ofereceu 4 horários" in x for x in p)


def test_disse_que_passa_para_a_recepcao_sem_a_linha():
    _, p = CL.revisar_resposta("Vou passar o seu pedido para a recepção confirmar o horário.")
    assert any("faltou a linha" in x for x in p)
    _, p = CL.revisar_resposta("Vou passar o seu pedido para a recepção.\n[AGENDAMENTO: Lia | Dr. Carlos | sábado | particular | ]")
    assert not any("faltou a linha" in x for x in p)


def test_revisao_pega_posso_remarcar():
    _, p = CL.revisar_resposta("Tenho às 9h na sexta. Posso remarcar para sexta 27/11 às 9h?")
    assert any("licença" in x for x in p)


# ---------- o 9 extra: a equipe digita com ele, o WhatsApp muitas vezes entrega sem ----------
import pytest    # noqa: E402


@pytest.mark.parametrize("equipe,whatsapp", [("5551999998888", "555199998888"), ("555199998888", "5551999998888")])
def test_acha_remarca_e_cancela_com_ou_sem_o_9(conf, equipe, whatsapp):
    it = marcar(conf, tel=equipe)
    ctx = ctx_de(conf, tel=whatsapp)
    assert it["id"] in CL.executar_ferramenta("consultas_do_paciente", {}, ctx)
    r = CL.executar_ferramenta("remarcar_consulta", {"consulta": it["id"], "profissional": "Dra. Ana Souza",
                                                     "data": "2026-11-27", "hora": "09:00"}, ctx)
    assert "Consulta remarcada" in r
    assert "Consulta cancelada" in CL.executar_ferramenta("cancelar_consulta", {"consulta": it["id"]}, ctx)


def test_o_9_nao_mistura_pessoas_diferentes(conf):
    marcar(conf, tel="5551999998888")
    for outro in ("555199998889", "555399998888", "555132998888"):
        assert "Nenhuma consulta" in CL.executar_ferramenta("consultas_do_paciente", {}, ctx_de(conf, tel=outro))
    assert AG.tel_unico("555132221234") == "555132221234"       # telefone fixo nao ganha 9


# ---------- horario livre negado ----------
def test_sugestao_diz_que_os_outros_horarios_tambem_estao_livres(conf, ferramenta):
    r = ferramenta("ver_horarios_livres", profissional="Dra. Ana Souza", data_inicial="2026-11-27", dias=1)
    assert "09:00" in r and "todos os horários das listas acima estão livres" in r


def test_negar_horario_sem_olhar_a_agenda_vira_problema(conf):
    nega = "Na sexta 27/11 só tenho 8h ou 11h30 com a Dra. Ana. Qual prefere?"
    assert CL.negou_sem_consultar("Às 9h", nega, [], conf)
    assert CL.negou_sem_consultar("Às 9h", nega, ["consultas_do_paciente({}) -> - código x"], conf)
    assert CL.negou_sem_consultar("pode ser 9h?", "Esse horário já está ocupado.", [], conf)
    assert not CL.negou_sem_consultar("Às 9h", nega, ['ver_horarios_livres({}) -> 08:00, 11:30'], conf)
    assert not CL.negou_sem_consultar("Às 9h", "Combinado, 9h. Qual é o seu nome completo?", [], conf)
    assert not CL.negou_sem_consultar("Sexta de manhã", nega, [], conf)
    assert not CL.negou_sem_consultar("Às 9h", "Vou passar para a equipe. [ENCAMINHAR: urgência]", [], conf)


@pytest.mark.parametrize("frase", ["Já marco para você com a Dra. Ana?", "Quer cancelar mesmo?", "Tem certeza que quer cancelar?"])
def test_pedir_confirmacao_e_apontado(conf, frase):
    assert any("licença" in p for p in CL.revisar_resposta(frase, conf=conf)[1])


def test_avisar_que_marcou_nao_e_pedir_confirmacao(conf):
    for frase in ("Já marquei para você. Até sexta!", "Sua consulta foi cancelada. Quer marcar outro dia?"):
        assert not any("licença" in p for p in CL.revisar_resposta(frase, conf=conf)[1])


# ---------- dizer que fez sem fazer ----------
def test_confirmar_cancelamento_que_nao_aconteceu(conf):
    it = marcar(conf)
    ctx = {**ctx_de(conf), "estado": {"mudanca": "cancelar"}}
    fala = "Cancelado! Sua consulta de quinta 26/11 às 9h foi cancelada.\n\nQuer marcar outra?"
    assert "cancelar_consulta" in CL.confirmou_sem_fazer(fala, ctx, [])
    CL.executar_ferramenta("cancelar_consulta", {"consulta": it["id"]}, ctx)
    assert CL.confirmou_sem_fazer(fala, ctx, []) == ""


def test_confirmar_marcacao_que_nao_aconteceu(conf):
    ctx = ctx_de(conf)
    assert "marcar_consulta" in CL.confirmou_sem_fazer("Pronto, consulta marcada para quinta 26/11 às 9h.", ctx, [])
    marcar(conf)
    assert CL.confirmou_sem_fazer("Sua consulta está marcada para quinta 26/11 às 9h.", ctx, []) == ""


def test_falar_de_cancelamento_antigo_nao_manda_cancelar_outra(conf):
    marcar(conf)
    ctx = {**ctx_de(conf), "estado": {"mudanca": None}}
    assert CL.confirmou_sem_fazer("A de segunda foi cancelada pela clínica.", ctx, []) == ""


def test_sem_o_codigo_usa_a_unica_consulta_dele(conf):
    marcar(conf)
    r = CL.executar_ferramenta("remarcar_consulta", {"consulta": "a de quinta 26/11 às 9h", "profissional": "Dra. Ana Souza",
                                                     "data": "2026-11-27", "hora": "09:00"}, ctx_de(conf))
    assert "Consulta remarcada" in r
    marcar(conf, hora="10:00")                                              # agora são duas: precisa do código
    r = CL.executar_ferramenta("cancelar_consulta", {"consulta": "a de quinta"}, ctx_de(conf))
    assert "Consulta não encontrada" in r


def test_insistiu_em_confirmar_sem_fazer_vai_para_a_equipe(conf, monkeypatch):
    import asyncio
    from types import SimpleNamespace as N
    marcar(conf)
    monkeypatch.setattr(CL, "ler_estado", lambda *a: {"mudanca": "cancelar", "fora_do_agendamento": True})
    monkeypatch.setattr(CL, "conferir_resposta", lambda *a: [])
    resp = N(content=[N(type="text", text="Cancelado! Sua consulta foi cancelada.")], stop_reason="end_turn",
             usage=N(input_tokens=1, output_tokens=1))
    monkeypatch.setattr(CL, "claude", lambda: N(messages=N(create=lambda **k: resp)))
    r = asyncio.run(CL.conversar_ia("s", [{"role": "user", "content": "cancela"}], ctx_de(conf), "tk"))
    assert "[ENCAMINHAR:" in r and "Cancelado" not in r


# ---------- o paciente já deu tudo: marcar em vez de perguntar ----------
LIVRE = "ver_horarios_livres({}) -> Horários livres:\nquinta 26/11 [2026-11-26]: 09:00, 17:00\nSUGESTÃO: 8h"
TUDO = {"profissional": "Dra. Ana", "horario": "17h", "nome": "Marcos", "convenio": "particular"}


def test_falta_marcar_so_quando_esta_livre_e_tem_tudo(conf):
    def falta(agenda=(LIVRE,), **e):
        return CL.falta_marcar({**ctx_de(conf), "estado": {**TUDO, **e}}, list(agenda))
    assert falta() == falta(convenio=None) == "marcar_consulta"      # forma de pagamento não é condição
    assert falta(horario="8h") == ""                      # não está na lista de livres
    assert falta(nome=None) == falta(convenio="Amil") == falta(profissional="tanto faz") == ""
    assert falta(agenda=[LIVRE, "marcar_consulta({}) -> Consulta marcada"]) == ""
    assert falta(ja_marcado=True) == falta(mudanca="cancelar") == ""
    assert falta(mudanca="remarcar", horario="9h") == ""  # sem consulta para remarcar
    marcar(conf)
    assert falta(mudanca="remarcar", horario="9h", nome=None) == "remarcar_consulta"


def test_pergunta_de_preco_nao_pode_ficar_sem_resposta():
    assert CL.preco_sem_resposta("Quanto custa um clareamento?", "Tenho hoje às 14h. Qual prefere?")
    assert not CL.preco_sem_resposta("Quanto custa a consulta?", "A consulta custa R$ 150.")
    assert not CL.preco_sem_resposta("Quanto custa?", "Vou confirmar. [ENCAMINHAR: preço]")


def test_so_mostra_horario_de_quem_atende_o_caso(conf):
    ctx = {**ctx_de(conf), "estado": {"quem_atende": ["Dra. Ana Souza"]}}
    r = CL.executar_ferramenta("ver_horarios_livres", {"data_inicial": "2026-11-26", "dias": 1}, ctx)
    assert "Dra. Ana" in r and "Fabio" not in r
    ctx["estado"] = {"quem_atende": ["Dr. Ninguém"]}
    assert "Fabio" in CL.executar_ferramenta("ver_horarios_livres", {"data_inicial": "2026-11-26", "dias": 1}, ctx)


def test_marca_de_encaminhar_escrita_errado_e_negrito(conf):
    assert CL.interpretar_resposta("Já aviso.\n[ENCAMINHER: urgência]")[1] == "urgência"
    assert CL.revisar_resposta("Tenho **quinta 26/11 às 9h**.", conf=conf)[0] == "Tenho *quinta 26/11 às 9h*."


def test_emoji_so_quando_o_dono_liga(conf):
    assert CL.revisar_resposta("Pronto! 🎯 Até lá ❤️", conf=conf)[0] == "Pronto! Até lá"
    assert "🎯" in CL.revisar_resposta("Pronto! 🎯", conf={**conf, "emoji": True})[0]
    assert CL.sem_emoji("1. Às 9h, R$ 89 é *isso*, coração") == "1. Às 9h, R$ 89 é *isso*, coração"
