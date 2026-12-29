"""Fluxo do cliente: conversou no WhatsApp -> entra com codigo no WhatsApp -> paga (Pix/cartao) -> numero na Evolution -> conecta.

Nada sai para fora: WhatsApp, Mercado Pago e Evolution sao de mentira.
"""
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import clinicas as CL

TEL = "5551988887777"


class Fora:
    """Registra tudo que iria para fora."""
    def __init__(self):
        self.whats = []          # (tel, texto) pelo numero de vendas
        self.avisos = []
        self.mp = []             # (metodo, caminho, corpo)
        self.evo = []            # (metodo, caminho, corpo)
        self.pagamentos = {}     # id -> resposta do GET /v1/payments/{id}
        self.funil = []
        self.estorno_ok = True
        self.estado_evo = "close"


@pytest.fixture
def fora(monkeypatch):
    f = Fora()

    async def whats(tel, texto):
        f.whats.append((tel, texto))
        return True

    async def aviso(texto, assunto=""):
        f.avisos.append(texto)

    async def mp(metodo, caminho, corpo=None, aparelho=""):
        f.aparelho = aparelho
        f.mp.append((metodo, caminho, corpo))
        if caminho == "/checkout/preferences":
            return 201, {"id": "pref1", "init_point": "https://mp.exemplo/pagar"}
        if caminho.endswith("/refunds"):
            return (201, {"id": "ref1", "status": "approved"}) if f.estorno_ok else (400, {"message": "saldo insuficiente"})
        if caminho.startswith("/v1/payments/"):
            pid = caminho.rsplit("/", 1)[1]
            return (200, f.pagamentos[pid]) if pid in f.pagamentos else (404, {})
        if caminho == "/v1/payments" and corpo.get("payment_method_id") == "pix":
            slug = corpo["external_reference"].split(":")[1]
            f.pagamentos["pix1"] = {"id": "pix1", "status": "pending", "external_reference": corpo["external_reference"],
                                    "transaction_amount": corpo["transaction_amount"]}
            return 201, {"id": "pix1", "status": "pending", "point_of_interaction": {"transaction_data": {
                "qr_code": "00020126PIXCOPIAECOLA", "qr_code_base64": "iVBORpix"}}}
        if caminho == "/v1/payments":
            if corpo["token"] == "tok-3ds":
                f.pagamentos["card3ds"] = {"id": "card3ds", "status": "pending", "status_detail": "pending_challenge",
                                           "external_reference": corpo["external_reference"], "payment_type_id": "credit_card",
                                           "transaction_amount": corpo["transaction_amount"],
                                           "three_ds_info": {"external_resource_url": "https://banco.exemplo/3ds", "creq": "CREQ"}}
                return 201, f.pagamentos["card3ds"]
            ok = corpo["token"] == "tok-bom"
            d = {"id": "card1", "status": "approved" if ok else "rejected",
                 "status_detail": {"tok-bom": "", "tok-risco": "cc_rejected_high_risk"}.get(
                     corpo["token"], "cc_rejected_insufficient_amount"),
                 "external_reference": corpo["external_reference"], "transaction_amount": corpo["transaction_amount"]}
            return 201, d
        return 404, {}

    async def evo(metodo, caminho, corpo=None, timeout=20):
        f.evo.append((metodo, caminho, corpo))
        if caminho.startswith("/instance/connectionState/"):
            return 200, {"instance": {"state": f.estado_evo}}
        if caminho.startswith("/instance/connect/"):
            return 200, ({"pairingCode": "WZYEH1YY", "base64": "data:image/png;base64,AAA"} if "number=" in caminho
                         else {"base64": "iVBORw0KGgo", "code": "2@abc"})
        if caminho.startswith("/message/sendText/"):
            return 201, {"key": {"id": "MSG-DO-ASSISTENTE"}}
        return 201, {"instance": {"instanceName": "x"}, "hash": "abc"}

    falso_main = types.ModuleType("main")
    falso_main.obter_funil = lambda tel: {"telefone": tel}
    falso_main.mudar_status = lambda tel, st, *a, **k: f.funil.append((tel, st))
    monkeypatch.setitem(sys.modules, "main", falso_main)
    monkeypatch.setattr(CL, "enviar_whatsapp_vendas", whats)
    monkeypatch.setattr(CL, "avisar_equipe_aga", aviso)
    monkeypatch.setattr(CL, "mp", mp)
    monkeypatch.setattr(CL, "_evo", evo)
    monkeypatch.setattr(CL, "MP_TOKEN", "APP_USR-teste")
    monkeypatch.setenv("EVOLUTION_URL", "https://evo.exemplo")
    monkeypatch.setenv("EVOLUTION_API_KEY", "chave")
    monkeypatch.delenv("CLINICA_PROVEDOR", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)      # sem IA, a nao ser no teste que pede
    CL.R.set("cl:plano", json.dumps({"nome": "a gente assume", "valor": "497", "instalacao": "300", "dias": "30"}))
    return f


@pytest.fixture
def cliente(fora):
    app = FastAPI()
    app.include_router(CL.router)
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def lead_que_conversou(r, tel=TEL):
    r.set(f"historico:{tel}", json.dumps([{"role": "user", "content": "oi"}]))
    r.set(f"lead_info:{tel}", json.dumps({"telefone": tel, "nome": "Clínica Sorriso Feliz", "cidade": "Campinas",
                                          "endereco": "Rua A, 10", "horario": "Seg a sex 8h-18h"}))


def codigo_enviado(fora) -> str:
    return CL.re.search(r"\b(\d{6})\b", fora.whats[-1][1]).group(1)


def entrar(cliente, fora, tel="(51) 98888-7777"):
    r1 = cliente.post("/entrar/whatsapp", data={"tel": tel})
    assert r1.status_code == 303 and r1.headers["location"].startswith("/entrar/codigo?t=")
    t = r1.headers["location"].split("t=")[1]
    return cliente.post("/entrar/codigo", data={"t": t, "codigo": codigo_enviado(fora)})


# ---------- entrar com o codigo no WhatsApp ----------
def test_numero_que_nunca_conversou_nao_recebe_codigo(cliente, fora):
    r = cliente.post("/entrar/whatsapp", data={"tel": "(51) 97777-6666"})
    assert r.headers["location"] == "/entrar/primeiro?tel=5551977776666"
    assert fora.whats == []
    assert "Chamar no WhatsApp" in cliente.get(r.headers["location"]).text


def test_numero_invalido(cliente, fora):
    r = cliente.post("/entrar/whatsapp", data={"tel": "1234"})
    assert "erro=" in r.headers["location"] and fora.whats == []


def test_lead_entra_e_a_conta_nasce_com_o_que_ele_contou(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    r = entrar(cliente, fora)
    assert fora.whats[0][0] == TEL and "vale por 10 minutos" in fora.whats[0][1]
    assert r.headers["location"] == "/primeiro-acesso"
    u = CL.usuario_por_tel(TEL)
    c = CL.obter_clinica(u["slug"])
    assert c["nome"] == "Clínica Sorriso Feliz" and c["situacao"] == "pendente" and c["lead"]["cidade"] == "Campinas"
    assert CL.obter_conf(u["slug"])["endereco"] == "Rua A, 10"
    assert "entrou" in c["etapas"]
    pag = cliente.get("/primeiro-acesso")
    assert "Campinas" in pag.text and "Clínica Sorriso Feliz" in pag.text
    r2 = cliente.post("/primeiro-acesso", data={"clinica": "Sorriso Feliz", "nome": "Dra. Bia", "email": "bia@x.com"})
    assert r2.headers["location"] == "/assinar"
    assert CL.obter_clinica(u["slug"])["nome"] == "Sorriso Feliz"
    # na segunda vez entra direto no painel, na mesma conta
    cliente.cookies.clear()
    assert entrar(cliente, fora).headers["location"] == "/painel"
    assert len(CL.listar_clinicas()) == 1


def test_o_que_ele_contou_na_conversa_vai_para_sua_clinica(cliente, fora, ambiente, monkeypatch):
    lead_que_conversou(ambiente)
    ambiente.set(f"historico:{TEL}", json.dumps([
        {"role": "assistant", "content": "Clareamento custa R$ 450"},
        {"role": "user", "content": "Aqui atendemos de segunda a sábado, 9h às 19h. Aceitamos Amil Dental. Sou a Dra. Bia, ortodontista."}]))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    pedidos = []

    def ia(pedido, chave, max_tokens=400):
        pedidos.append(pedido)
        return {"funcionamento": "Seg a sáb 9h-19h", "convenios": "Amil Dental", "endereco": "",
                "profissionais": [{"nome": "Dra. Bia", "especialidades": "Ortodontia"}]}
    monkeypatch.setattr(CL, "_ia_aux", ia)
    entrar(cliente, fora)
    assert "DENTISTA: Aqui atendemos" in pedidos[0] and "fingir ser um paciente" in pedidos[0]
    slug = CL.usuario_por_tel(TEL)["slug"]
    conf = CL.obter_conf(slug)
    assert conf["funcionamento"] == "Seg a sáb 9h-19h" and conf["convenios"] == "Amil Dental"
    assert conf["endereco"] == "Rua A, 10"           # a conversa nao disse: fica o da captacao
    assert conf["profissionais"][0]["nome"] == "Dra. Bia" and conf["profissionais"][0]["id"]
    tela = cliente.get("/primeiro-acesso").text
    assert "Amil Dental" in tela and "Dra. Bia" in tela


def test_numero_sem_o_9_acha_a_mesma_conta(cliente, fora, ambiente):
    ambiente.set("historico:555188887777", "[]")     # o WhatsApp guardou sem o 9
    entrar(cliente, fora, "51 8888-7777")
    assert fora.whats[0][0] == TEL
    assert CL.usuario_por_tel("555188887777")["email"] == f"tel:{TEL}"


def test_codigo_errado_e_limite_de_tentativas(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    t = cliente.post("/entrar/whatsapp", data={"tel": TEL}).headers["location"].split("t=")[1]
    certo = codigo_enviado(fora)
    errado = "000000" if certo != "000000" else "111111"
    for _ in range(CL.CODIGO_TENTATIVAS):
        r = cliente.post("/entrar/codigo", data={"t": t, "codigo": errado})
        assert "Código errado" in unquote(r.headers["location"])
    r = cliente.post("/entrar/codigo", data={"t": t, "codigo": certo})
    assert r.headers["location"].startswith("/entrar?erro=")     # bloqueou: precisa pedir outro
    assert CL.usuario_por_tel(TEL) is None


def test_toque_duplo_no_entrar_entra_igual(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    t = cliente.post("/entrar/whatsapp", data={"tel": TEL}).headers["location"].split("t=")[1]
    corpo = {"t": t, "codigo": codigo_enviado(fora)}
    r1, r2 = (cliente.post("/entrar/codigo", data=corpo) for _ in range(2))
    assert r1.headers["location"] == r2.headers["location"] == "/primeiro-acesso"
    assert "set-cookie" in r2.headers
    assert len(CL.R.keys("cl:*:cfg")) == 1                                       # uma clinica so


def test_toque_repetido_nao_afrouxa_o_codigo(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    t = cliente.post("/entrar/whatsapp", data={"tel": TEL}).headers["location"].split("t=")[1]
    certo = codigo_enviado(fora)
    cliente.post("/entrar/codigo", data={"t": t, "codigo": certo})
    r = cliente.post("/entrar/codigo", data={"t": "outro", "codigo": certo})      # so vale no mesmo formulario
    assert "venceu" in unquote(r.headers["location"])
    r = cliente.post("/entrar/codigo", data={"t": t, "codigo": "000000" if certo != "000000" else "111111"})
    assert "venceu" in unquote(r.headers["location"])
    r = cliente.post("/entrar/codigo", data={"t": t, "codigo": certo})            # errou uma vez: acabou
    assert "venceu" in unquote(r.headers["location"]) and "set-cookie" not in r.headers


def test_toque_repetido_vence_em_dois_minutos(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    chave = CL.R.keys("cl:cod_usado:*")[0]
    assert 0 < CL.R.ttl(chave) <= 120


def test_conta_antiga_de_email_entra_pelo_whatsapp_de_avisos(cliente, fora):
    CL.salvar_clinica({"slug": "antiga", "nome": "Antiga", "situacao": "ativa", "recepcao_tel": "51988887777",
                       "webhook_chave": "k"})
    CL.salvar_usuario({"email": "dona@antiga.com", "nome": "Dona", "slug": "antiga", "hash": CL.hash_senha("12345678")})
    r = entrar(cliente, fora)
    assert r.headers["location"] == "/painel"
    assert CL.usuario_por_tel(TEL)["email"] == "dona@antiga.com"


def test_desvincular_numero_da_conta_antiga(cliente, fora):
    CL.salvar_clinica({"slug": "antiga", "nome": "Antiga", "situacao": "ativa", "recepcao_tel": "51988887777",
                       "webhook_chave": "k"})
    CL.salvar_usuario({"email": "dona@antiga.com", "nome": "Dona", "slug": "antiga", "hash": "x"})
    entrar(cliente, fora)
    assert CL.tels_da_clinica("antiga") == [(TEL, "dona@antiga.com")]
    html = CL.asyncio.run(CL.admin_clinica("antiga", admin="a")).body.decode()
    assert "Desvincular" in html and "(51) 98888-7777" in html
    CL.asyncio.run(CL.admin_desvincular_tel("antiga", tel=TEL, admin="a"))
    assert CL.usuario_por_tel(TEL) is None and CL.tels_da_clinica("antiga") == []
    cliente.cookies.clear()
    CL.R.set(f"historico:{TEL}", "[]")                                           # ele conversou com o numero de vendas
    assert entrar(cliente, fora).headers["location"] == "/primeiro-acesso"     # agora nasce conta nova
    assert CL.usuario_por_tel(TEL)["email"] == f"tel:{TEL}"


def test_muitos_codigos_pedidos(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    for _ in range(3):
        cliente.post("/entrar/whatsapp", data={"tel": TEL})
    r = cliente.post("/entrar/whatsapp", data={"tel": TEL})
    assert "Muitos" in unquote(r.headers["location"]) and len(fora.whats) == 3


# ---------- pagar com Pix ou cartao ----------
def pagamento(fora, pid, slug, status="approved", valor=797.0):
    fora.pagamentos[pid] = {"id": pid, "status": status, "transaction_amount": valor, "payment_type_id": "bank_transfer",
                            "external_reference": f"aga-pag:{slug}:ab12"}


def test_pagar_pix_ativa_cria_evolution_e_manda_link(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    tela = cliente.get("/assinar").text
    assert "Pagar com Pix" in tela and "R$ 300,00 de instalação" in tela and "R$ 797,00" in tela
    r = cliente.post("/pagar")
    assert r.headers["location"] == "https://mp.exemplo/pagar"
    corpo = fora.mp[-1][2]
    assert corpo["items"][0]["unit_price"] == 797.0
    assert corpo["payment_methods"]["excluded_payment_types"] == [{"id": "ticket"}]
    assert corpo["external_reference"].startswith(f"aga-pag:{slug}:")

    pagamento(fora, "999", slug)
    assert CL.asyncio.run(CL.tratar_webhook_mp("payment", "999")) is True
    c = CL.obter_clinica(slug)
    assert CL.situacao(c) == "ativa" and c["instalacao_paga"]
    assert c["provedor"] == "evolution" and c["evo_instance"] == f"aga-{slug}"
    criar = [x for x in fora.evo if x[1] == "/instance/create"][0][2]
    assert criar["webhook"]["url"] == CL.url_webhook(c) and "MESSAGES_UPSERT" in criar["webhook"]["events"]
    assert (TEL, "pagou") in fora.funil and "pagou" in c["etapas"]
    assert "/painel/whatsapp" in fora.whats[-1][1]
    assert any("Clínica nova pagou" in a for a in fora.avisos)
    fim = datetime.fromisoformat(c["pago_ate"])
    # o mesmo aviso de novo (ou a volta do pagamento) nao soma outro periodo
    CL.asyncio.run(CL.tratar_webhook_mp("payment", "999"))
    r2 = cliente.get("/pagar/retorno?payment_id=999&status=approved")
    assert r2.headers["location"] == "/painel/whatsapp?pago=1"
    assert datetime.fromisoformat(CL.obter_clinica(slug)["pago_ate"]) == fim
    assert len([x for x in fora.evo if x[1] == "/instance/create"]) == 1


def test_pix_pendente_e_periodo_que_vence(cliente, fora, ambiente, relogio):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    pagamento(fora, "1", slug, status="pending")
    r = cliente.get("/pagar/retorno?payment_id=1&status=pending")
    assert r.headers["location"].startswith("/painel?msg=") and CL.situacao(CL.obter_clinica(slug)) == "pendente"
    pagamento(fora, "1", slug)
    cliente.get("/pagar/retorno?payment_id=1")
    assert CL.situacao(CL.obter_clinica(slug)) == "ativa"
    # perto de vencer: aviso para pagar o proximo, sem instalacao
    relogio.ajustar(datetime(2026, 12, 20, 13, 0, tzinfo=timezone.utc))     # pagou em 23/11: vale ate 23/12
    assert "Pagar o próximo" in CL.html_faixa_assinatura(CL.obter_clinica(slug))
    assert "instalação" not in cliente.get("/assinar").text
    # venceu: para de responder
    relogio.ajustar(datetime(2026, 12, 25, 13, 0, tzinfo=timezone.utc))
    assert CL.situacao(CL.obter_clinica(slug)) == "bloqueada"
    pagamento(fora, "2", slug, valor=497.0)
    CL.asyncio.run(CL.tratar_webhook_mp("payment", "2"))
    c = CL.obter_clinica(slug)
    assert CL.situacao(c) == "ativa"
    assert datetime.fromisoformat(c["pago_ate"]) > datetime(2027, 1, 20, tzinfo=timezone.utc)


# ---------- conectar: codigo no celular ou QR Code ----------
def clinica_paga(fora, ambiente):
    CL.salvar_clinica({"slug": "sf", "nome": "Sorriso", "situacao": "ativa", "recepcao_tel": TEL, "webhook_chave": "k",
                       "provedor": "evolution", "evo_instance": "aga-sf", "bot_ativo": True})
    CL.salvar_usuario({"email": f"tel:{TEL}", "nome": "", "slug": "sf", "tel": TEL})
    CL.ligar_tel_ao_usuario(TEL, f"tel:{TEL}")
    ambiente.set(f"historico:{TEL}", "[]")


def test_conectar_pelo_codigo_e_pelo_qr(cliente, fora, ambiente):
    clinica_paga(fora, ambiente)
    entrar(cliente, fora)
    tela = cliente.get("/painel/whatsapp").text
    assert "Gerar código" in tela and "(51) 98888-7777" in tela
    tela = cliente.get("/painel/whatsapp?modo=codigo&numero=51988887777").text
    assert "WZYE-H1YY" in tela and "Conectar com número de telefone" in tela
    assert fora.evo[-1][1] == f"/instance/connect/aga-sf?number={TEL}"
    tela = cliente.get("/painel/whatsapp?modo=qr").text
    assert 'src="data:image/png;base64,iVBORw0KGgo"' in tela
    fora.estado_evo = "open"
    ambiente.delete("cl:sf:zapi_status")       # o aviso de conexao da Evolution limpa esse cache
    assert cliente.get("/painel/whatsapp/estado").json() == {"estado": "conectado"}
    assert "está conectado" in cliente.get("/painel/whatsapp").text


def evo_msg(texto, de_mim=False, mid="M1"):
    return {"event": "messages.upsert", "instance": "aga-sf",
            "data": {"key": {"remoteJid": "5511977776666@s.whatsapp.net", "fromMe": de_mim, "id": mid},
                     "pushName": "Paciente", "message": {"conversation": texto}}}


def test_webhook_evolution_da_clinica(cliente, fora, ambiente, monkeypatch):
    clinica_paga(fora, ambiente)
    respondidas = []
    monkeypatch.setattr(CL, "agendar_resposta", lambda slug, tel: respondidas.append(tel))
    assert cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi, tem horário amanhã?")).json() == {"status": "ok"}
    assert respondidas == ["5511977776666"]
    # o que o assistente mandou volta como fromMe: nao pausa a conversa
    CL.asyncio.run(CL.enviar(CL.obter_clinica("sf"), "5511977776666", "Tem sim"))
    cliente.post("/webhook/clinica/sf/k", json=evo_msg("Tem sim", de_mim=True, mid="MSG-DO-ASSISTENTE"))
    assert CL.conv("sf", "5511977776666")["estado"] == "assistente"
    # a recepcao respondeu pelo celular: pausa
    cliente.post("/webhook/clinica/sf/k", json=evo_msg("Aqui é a Ana", de_mim=True, mid="OUTRA"))
    assert CL.conv("sf", "5511977776666")["estado"] == "humano"
    # conectou: marca a etapa uma vez
    cliente.post("/webhook/clinica/sf/k", json={"event": "connection.update", "instance": "aga-sf", "data": {"state": "open"}})
    assert "conectou" in CL.obter_clinica("sf")["etapas"]
    assert ambiente.sismember("cl:etapa:conectou", "sf")


def test_clinica_vencida_nao_responde(cliente, fora, ambiente, monkeypatch):
    clinica_paga(fora, ambiente)
    c = CL.obter_clinica("sf")
    c["pago_ate"] = "2026-11-01T00:00:00-03:00"
    CL.salvar_clinica(c)
    respondidas = []
    monkeypatch.setattr(CL, "agendar_resposta", lambda slug, tel: respondidas.append(tel))
    cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi"))
    assert respondidas == []


def test_pix_transparente_dentro_do_site(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    assert 'name="email"' in cliente.get("/assinar").text          # entrou pelo WhatsApp: pede e-mail para o recibo
    r = cliente.post("/pagar/pix", data={"email": "bia@x.com"})
    assert r.headers["location"] == "/pagar/pix"
    corpo = fora.mp[-1][2]
    assert corpo["payment_method_id"] == "pix" and corpo["transaction_amount"] == 797.0
    assert corpo["payer"]["email"] == "bia@x.com" and corpo["external_reference"].startswith(f"aga-pag:{slug}:")
    tela = cliente.get("/pagar/pix").text
    assert "00020126PIXCOPIAECOLA" in tela and "data:image/png;base64,iVBORpix" in tela and 'data-esperar="1"' in tela
    assert cliente.get("/pagar/estado").json() == {"ativa": False}
    fora.pagamentos["pix1"]["status"] = "approved"
    ambiente.delete(f"cl:{slug}:pag_conferido")
    assert cliente.get("/pagar/estado").json() == {"ativa": True}       # conferiu direto no Mercado Pago
    assert CL.obter_clinica(slug)["evo_instance"] == f"aga-{slug}"


def test_pix_clique_duplo_nao_gera_dois(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    antes = len(fora.mp)
    assert cliente.post("/pagar/pix", data={"email": "bia@x.com"}).headers["location"] == "/pagar/pix"
    assert cliente.post("/pagar/pix", data={"email": "bia@x.com"}).headers["location"] == "/pagar/pix"
    assert len(fora.mp) == antes + 1                                  # o segundo clique reaproveita o mesmo Pix
    assert "Gerando o Pix" in cliente.get("/assinar").text


def test_cartao_transparente(cliente, fora, ambiente, monkeypatch):
    monkeypatch.setattr(CL, "MP_PUBLIC_KEY", "APP_USR-publica")
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    tela = cliente.get("/assinar").text
    assert "cardPayment" in tela and "APP_USR-publica" in tela
    ruim = cliente.post("/pagar/cartao", json={"token": "tok-ruim", "payment_method_id": "visa", "installments": 1,
                                               "transaction_amount": 1, "payer": {"email": "bia@x.com"}}).json()
    assert ruim["ok"] is False and "Saldo ou limite" in ruim["erro"]
    bom = cliente.post("/pagar/cartao", json={"token": "tok-bom", "payment_method_id": "visa", "installments": 1,
                                              "transaction_amount": 1, "payer": {"email": "bia@x.com",
                                              "identification": {"type": "CPF", "number": "123.456.789-09"}}}).json()
    assert bom == {"ok": True, "ir": "/painel/whatsapp?pago=1"}
    corpo = fora.mp[-1][2]
    assert corpo["transaction_amount"] == 797.0                       # o valor vem do servidor, nao do navegador
    assert corpo["payer"]["identification"]["number"] == "12345678909"
    assert CL.situacao(CL.obter_clinica(slug)) == "ativa"


def test_cartao_manda_dados_ao_antifraude_e_explica_recusa(cliente, fora, ambiente, monkeypatch, capsys):
    monkeypatch.setattr(CL, "MP_PUBLIC_KEY", "APP_USR-publica")
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    tela = cliente.get("/assinar").text
    assert "MP_DEVICE_SESSION_ID" in tela and "cardholderName" in tela
    pedido = {"token": "tok-risco", "payment_method_id": "master", "installments": 1, "payer": {"email": "bia@x.com"},
              "aparelho": "armor.abc-123", "titular": "BIA  SOUZA LIMA"}
    r = cliente.post("/pagar/cartao", json=pedido).json()
    assert r["ok"] is False and "Pague com Pix" in r["erro"]
    corpo = fora.mp[-1][2]
    info = corpo["additional_info"]
    assert fora.aparelho == "armor.abc-123"
    assert info["payer"]["first_name"] == "BIA" and corpo["payer"]["last_name"] == "SOUZA LIMA"
    assert info["payer"]["phone"] == {"area_code": TEL[2:4], "number": TEL[4:]}
    assert info["items"][0]["unit_price"] == corpo["transaction_amount"]
    assert "cc_rejected_high_risk" in capsys.readouterr().out         # o motivo fica no log
    cliente.post("/pagar/cartao", json={**pedido, "aparelho": "x\r\nAuthorization: y", "titular": ""})
    assert fora.aparelho == "" and "first_name" not in fora.mp[-1][2]["payer"]


@pytest.mark.parametrize("aprova", [True, False])
def test_cartao_com_confirmacao_do_banco(cliente, fora, ambiente, monkeypatch, aprova):
    monkeypatch.setattr(CL, "MP_PUBLIC_KEY", "APP_USR-publica")
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    r = cliente.post("/pagar/cartao", json={"token": "tok-3ds", "payment_method_id": "master", "payer": {"email": "bia@x.com"}},
                     headers={"user-agent": "iPhone Mobile"}).json()
    assert r == {"ok": True, "confirmar": {"id": "card3ds", "url": "https://banco.exemplo/3ds", "creq": "CREQ"}}
    corpo = fora.mp[-1][2]
    assert corpo["three_d_secure_mode"] == "optional" and corpo["binary_mode"] is False
    assert corpo["additional_info"]["payer"]["authentication_type"] == "MOBILE"
    assert cliente.get("/pagar/cartao/estado?id=card3ds").json() == {"ok": True, "espera": True}
    assert CL.situacao(CL.obter_clinica(slug)) != "ativa"
    fora.pagamentos["card3ds"].update({"status": "approved", "status_detail": "accredited"} if aprova else
                                      {"status": "rejected", "status_detail": "cc_rejected_3ds_challenge"})
    r = cliente.get("/pagar/cartao/estado?id=card3ds").json()
    c = CL.obter_clinica(slug)
    if aprova:
        assert r == {"ok": True, "ir": "/painel/whatsapp?pago=1"} and CL.situacao(c) == "ativa"
    else:
        assert r["ok"] is False and "não confirmou" in r["erro"]
        assert CL.situacao(c) != "ativa" and "pagamento_pend" not in c


def test_estado_do_cartao_nao_mostra_pagamento_de_outra_clinica(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    fora.pagamentos["alheio"] = {"id": "alheio", "status": "approved", "external_reference": "aga-pag:outra:1"}
    assert cliente.get("/pagar/cartao/estado?id=alheio").json()["ok"] is False
    assert cliente.get("/pagar/cartao/estado?id=../x").json()["ok"] is False


# ---------- assinatura pelo admin: dias gratis, retirar e devolver ----------
def test_admin_da_dias_gratis_para_lead_e_soma_depois(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    assert CL.situacao(CL.obter_clinica(slug)) == "pendente"
    CL.asyncio.run(CL.admin_liberar_dias(slug, dias=7, admin="a"))
    c = CL.obter_clinica(slug)
    assert CL.situacao(c) == "ativa" and c["evo_instance"] == f"aga-{slug}"
    assert (TEL, "pagou") not in fora.funil and "pagou" not in (c.get("etapas") or {})   # cortesia nao e venda
    assert fora.whats[-1][1].startswith("Sua conta está liberada") and "/painel/whatsapp" in fora.whats[-1][1]
    assert any("dias grátis" in a for a in fora.avisos)
    fim = datetime.fromisoformat(c["pago_ate"])
    assert 6 <= (fim - CL.agora()).days <= 7
    CL.asyncio.run(CL.admin_liberar_dias(slug, dias=3, admin="a"))
    assert datetime.fromisoformat(CL.obter_clinica(slug)["pago_ate"]) == fim + timedelta(days=3)
    html = CL.asyncio.run(CL.admin_clinica(slug, admin="a")).body.decode()
    assert "Retirar assinatura" in html and "liberou 3 dias grátis" in html


def test_admin_retira_assinatura_e_reativa(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    CL.asyncio.run(CL.admin_liberar_dias(slug, dias=30, admin="a"))
    c = CL.obter_clinica(slug)
    c["bot_ativo"] = True
    CL.salvar_clinica(c)
    CL.asyncio.run(CL.admin_retirar_assinatura(slug, admin="a"))
    c = CL.obter_clinica(slug)
    assert CL.situacao(c) == "bloqueada" and datetime.fromisoformat(c["pago_ate"]) <= CL.agora()
    assert c["bot_ativo"] is True                       # o liga/desliga da clinica fica; quem trava e a situacao
    tela = cliente.get("/painel").text
    assert "Assinar de novo" in tela and "Ligado, respondendo" not in tela
    assert cliente.get("/painel/whatsapp").headers["location"] == "/assinar"
    avisos = len(fora.avisos)
    CL.asyncio.run(CL.admin_liberar_dias(slug, dias=5, admin="a"))
    assert CL.situacao(CL.obter_clinica(slug)) == "ativa"
    assert len(fora.avisos) == avisos                   # ja era cliente: nao avisa de novo nem cria outro numero
    assert len([x for x in fora.evo if x[1] == "/instance/create"]) == 1


def test_admin_devolve_o_dinheiro_so_com_confirmacao(cliente, fora, ambiente):
    lead_que_conversou(ambiente)
    entrar(cliente, fora)
    slug = CL.usuario_por_tel(TEL)["slug"]
    pagamento(fora, "999", slug)
    CL.asyncio.run(CL.tratar_webhook_mp("payment", "999"))
    html = CL.asyncio.run(CL.admin_clinica(slug, admin="a")).body.decode()
    assert "Devolver o dinheiro" in html
    r = CL.asyncio.run(CL.admin_estornar(slug, payment_id="999", confirmar="", retirar="1", admin="a"))
    assert "marque" in unquote(r.headers["location"]) and not any(x[1].endswith("/refunds") for x in fora.mp)
    fora.estorno_ok = False
    r = CL.asyncio.run(CL.admin_estornar(slug, payment_id="999", confirmar="1", retirar="1", admin="a"))
    assert "saldo insuficiente" in unquote(r.headers["location"]) and CL.situacao(CL.obter_clinica(slug)) == "ativa"
    fora.estorno_ok = True
    r = CL.asyncio.run(CL.admin_estornar(slug, payment_id="999", confirmar="1", retirar="1", admin="a"))
    assert ("POST", "/v1/payments/999/refunds", {}) in fora.mp
    c = CL.obter_clinica(slug)
    assert c["pagamentos"][-1]["estornado"] and CL.situacao(c) == "bloqueada"
    r = CL.asyncio.run(CL.admin_estornar(slug, payment_id="999", confirmar="1", retirar="", admin="a"))
    assert "já foi devolvido" in unquote(r.headers["location"])


# ---------- mensagem que o provedor entrega duas vezes ----------
def test_mesma_mensagem_duas_vezes_conta_uma(cliente, fora, ambiente, monkeypatch):
    clinica_paga(fora, ambiente)
    respondidas = []
    monkeypatch.setattr(CL, "agendar_resposta", lambda slug, tel: respondidas.append(tel))
    assert cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi")).json() == {"status": "ok"}
    assert cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi")).json() == {"status": "repetida"}
    assert len(respondidas) == 1 and len(CL.historico("sf", "5511977776666")) == 1
    # o mesmo texto de novo, com outro id, e outra mensagem
    assert cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi", mid="M2")).json() == {"status": "ok"}


def test_mensagem_que_deu_erro_vale_se_vier_de_novo(cliente, fora, ambiente, monkeypatch):
    clinica_paga(fora, ambiente)
    monkeypatch.setattr(CL, "agendar_resposta", lambda slug, tel: None)
    original = CL.registrar_msg
    monkeypatch.setattr(CL, "registrar_msg", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi"))
    monkeypatch.setattr(CL, "registrar_msg", original)
    assert cliente.post("/webhook/clinica/sf/k", json=evo_msg("Oi")).json() == {"status": "ok"}


# ---------- o 9 extra nao abre duas conversas ----------
def test_aviso_da_equipe_e_resposta_do_paciente_ficam_na_mesma_conversa(cliente, fora, ambiente, monkeypatch):
    clinica_paga(fora, ambiente)
    monkeypatch.setattr(CL, "agendar_resposta", lambda slug, tel: None)
    s = {"clinica": CL.obter_clinica("sf"), "usuario": {"email": "a@b.c", "nome": "Ana"}}
    CL.asyncio.run(CL._avisar_paciente(s, {"tel": "5551977776666"}, "Sua consulta foi remarcada."))
    m = evo_msg("Obrigado!")
    m["data"]["key"]["remoteJid"] = "555177776666@s.whatsapp.net"       # como o WhatsApp entrega no Sul
    cliente.post("/webhook/clinica/sf/k", json=m)
    assert [x["papel"] for x in CL.historico("sf", "5551977776666")] == ["equipe", "paciente"]
    assert not CL.R.exists(CL.K("sf", "conv", "555177776666"))
