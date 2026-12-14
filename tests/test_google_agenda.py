"""Google Agenda opcional: a nossa agenda continua a principal; se conectado, consultas vão para o Google
e compromissos do Google ocupam o horário aqui."""
import json
import time
from datetime import date

import httpx
import pytest

import agenda as AG
import google_agenda as GA
from conftest import SLUG, ANA


class Resp:
    def __init__(self, code=200, d=None):
        self.status_code, self._d = code, d or {}
        self.content = json.dumps(self._d).encode()
        self.text = self.content.decode()

    def json(self):
        return self._d


@pytest.fixture
def google(monkeypatch, ambiente):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "seg")
    chamadas, eventos = [], []

    def request(metodo, url, **kw):
        chamadas.append((metodo, url, kw))
        if metodo == "GET":
            return Resp(200, {"items": eventos})
        if metodo == "POST":
            return Resp(200, {"id": "g1"})
        return Resp(200, {"id": "g1"} if metodo == "PATCH" else {})
    monkeypatch.setattr(httpx, "request", request)
    ambiente.set(f"cl:{SLUG}:google", json.dumps({"refresh_token": "r", "access_token": "a", "expira": time.time() + 999}))
    return chamadas, eventos


def test_sem_conectar_nada_vai_para_o_google(conf, monkeypatch):
    def proibido(*a, **k):
        raise AssertionError("nao devia chamar o Google")
    monkeypatch.setattr(httpx, "request", proibido)
    ok, it = AG.reservar(SLUG, conf, ANA, date(2026, 11, 24), "09:00", {"paciente": "Maria"})
    assert ok and "google_id" not in it


def test_consulta_marcada_remarcada_e_cancelada_vai_para_o_google(conf, google):
    chamadas, _ = google
    ok, it = AG.reservar(SLUG, conf, ANA, date(2026, 11, 24), "09:00", {"paciente": "Maria", "tel": "5511999990000"})
    assert ok and it["google_id"] == "g1" and AG.obter(SLUG, it["id"])["google_id"] == "g1"
    post = [c for c in chamadas if c[0] == "POST"][0]
    assert post[2]["json"]["extendedProperties"]["private"]["aga_id"] == it["id"]
    assert post[2]["json"]["start"]["dateTime"].startswith("2026-11-24T09:00:00")
    ok, it = AG.mover(SLUG, conf, it["id"], ANA, date(2026, 11, 24), "10:00")
    assert ok and any(c[0] == "PATCH" and c[1].endswith("/events/g1") for c in chamadas)
    AG.cancelar(SLUG, it["id"])
    assert any(c[0] == "DELETE" and c[1].endswith("/events/g1") for c in chamadas)


def test_simulacao_nao_vai_para_o_google(conf, google):
    chamadas, _ = google
    ok, it = AG.reservar(SLUG, conf, ANA, date(2026, 11, 24), "09:00", {"paciente": "Maria"}, sim=True)
    assert ok and not [c for c in chamadas if c[0] == "POST"]


def test_compromisso_do_google_ocupa_o_horario(conf, google):
    _, eventos = google
    eventos += [{"start": {"dateTime": "2026-11-24T09:00:00-03:00"}, "end": {"dateTime": "2026-11-24T10:00:00-03:00"}},
                {"start": {"dateTime": "2026-11-24T14:00:00-03:00"}, "end": {"dateTime": "2026-11-24T15:00:00-03:00"},
                 "transparency": "transparent"},
                {"start": {"dateTime": "2026-11-24T16:00:00-03:00"}, "end": {"dateTime": "2026-11-24T17:00:00-03:00"},
                 "extendedProperties": {"private": {"aga_id": "x"}}}]
    livres = AG.livres_no_dia(SLUG, conf, ANA, date(2026, 11, 24), False)
    assert "09:00" not in livres and "09:30" not in livres and "10:00" in livres
    assert "14:00" in livres and "16:00" in livres          # "livre" no Google e evento nosso nao bloqueiam
    ok, motivo = AG.reservar(SLUG, conf, ANA, date(2026, 11, 24), "09:00", {"paciente": "Maria"})
    assert not ok


def test_compromisso_so_para_um_profissional(conf, google):
    _, eventos = google
    eventos.append({"start": {"dateTime": "2026-11-24T14:00:00-03:00"}, "end": {"dateTime": "2026-11-24T15:00:00-03:00"}})
    GA.escolher_prof(SLUG, "fab1")
    assert "14:00" in AG.livres_no_dia(SLUG, conf, ANA, date(2026, 11, 24), False)


def test_dia_inteiro_ocupado_bloqueia_o_dia(conf, google):
    _, eventos = google
    eventos.append({"start": {"date": "2026-11-24"}, "end": {"date": "2026-11-25"}})
    assert not AG.livres_no_dia(SLUG, conf, ANA, date(2026, 11, 24), False)
    assert AG.livres_no_dia(SLUG, conf, ANA, date(2026, 11, 25), False)


def test_conectar_pelo_painel(monkeypatch, ambiente):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "seg")
    url = GA.url_autorizacao("https://app/painel/google/retorno", "st")
    assert "access_type=offline" in url and "calendar.events" in url
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp(200, {"refresh_token": "r", "access_token": "a", "expires_in": 3600}))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp(200, {"email": "dono@gmail.com"}))
    assert GA.trocar_codigo(SLUG, "code", "https://app/painel/google/retorno") == ""
    assert GA.conectado(SLUG) and GA.dados(SLUG)["email"] == "dono@gmail.com"
    GA.desconectar(SLUG)
    assert not GA.conectado(SLUG)


def test_card_da_agenda(monkeypatch, ambiente):
    import painel_google as PG
    assert PG.card(SLUG, [ANA]) == ""                     # sem as variaveis do Google, nao aparece
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "seg")
    assert "Integrar com o Google Agenda" in PG.card(SLUG, [ANA])
    ambiente.set(f"cl:{SLUG}:google", json.dumps({"refresh_token": "r", "email": "dono@gmail.com"}))
    html = PG.card(SLUG, [ANA])
    assert "dono@gmail.com" in html and "Só Dra. Ana Souza" in html


def test_conectar_sem_a_caixa_da_agenda_nao_conecta(monkeypatch, ambiente):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "seg")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp(200, {
        "refresh_token": "r", "access_token": "a", "expires_in": 3600,
        "scope": "https://www.googleapis.com/auth/userinfo.email openid"}))
    assert GA.trocar_codigo(SLUG, "code", "https://app/painel/google/retorno") == GA.FALTOU_AGENDA
    assert not GA.conectado(SLUG)


def test_403_sem_permissao_desconecta_e_avisa(conf, google, monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: Resp(403, {"error": {"message": "Request had insufficient authentication scopes."}}))
    ok, it = AG.reservar(SLUG, conf, ANA, date(2026, 11, 24), "09:00", {"paciente": "Maria"})
    assert ok and not it.get("google_id")
    assert not GA.conectado(SLUG) and "permissão da agenda" in GA.dados(SLUG)["erro"]
    import painel_google as PG
    assert "permissão da agenda" in PG.card(SLUG, [ANA])


def test_ao_conectar_leva_as_consultas_que_ja_existiam(conf, ambiente, monkeypatch):
    from datetime import datetime, timedelta
    amanha = datetime.now(AG.BR).date() + timedelta(days=1)
    while amanha.weekday() >= 5:
        amanha += timedelta(days=1)
    ok, it = AG.reservar(SLUG, conf, ANA, amanha, "09:00", {"paciente": "Maria"})
    assert ok and not it.get("google_id")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "seg")
    monkeypatch.setattr(httpx, "request", lambda m, u, **k: Resp(200, {"id": "g9"} if m == "POST" else {"items": []}))
    ambiente.set(f"cl:{SLUG}:google", json.dumps({"refresh_token": "r", "access_token": "a", "expira": time.time() + 999}))
    assert AG.enviar_ao_google(SLUG) == 1
    assert AG.obter(SLUG, it["id"])["google_id"] == "g9"
    assert AG.enviar_ao_google(SLUG) == 0
