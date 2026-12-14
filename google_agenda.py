"""
Integração opcional com o Google Agenda.

A agenda principal continua sendo a nossa (agenda.py). Se o dono quiser, conecta o Google Agenda dele
em /painel/agenda (botão "Integrar com o Google Agenda") e então:
- cada consulta marcada, remarcada ou cancelada na nossa agenda vira, muda ou some no Google;
- o que ele marcar direto no Google (compromissos com "ocupado") deixa o horário ocupado na nossa agenda,
  para todos os profissionais ou só para um (escolha na mesma tela).

Precisa no Railway: GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET (cliente OAuth "Aplicativo da Web" no Google Cloud,
com a API Google Calendar ligada e o endereço de retorno {APP_URL}/painel/google/retorno).
Sem elas o botão não aparece.

Redis: cl:{slug}:google (json: refresh_token, access_token, expira, calendario, prof_id, email, conectado_em)
       cl:{slug}:google:cache (eventos do Google dos próximos dias, por 2 minutos)
Tudo aqui é "melhor esforço": se o Google falhar, a nossa agenda segue funcionando e o erro só vai para o log.
"""
import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
import redis

R = redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379"), decode_responses=True)
BR = timezone(timedelta(hours=-3))
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"
ESCOPOS = "https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/userinfo.email openid"
CACHE_SEG = 120
JANELA_DIAS = 21


def _cid() -> str:
    return os.environ.get("GOOGLE_CLIENT_ID", "")


def disponivel() -> bool:
    return bool(_cid() and os.environ.get("GOOGLE_CLIENT_SECRET"))


def _k(slug: str, *p) -> str:
    return ":".join(["cl", slug, "google", *p])


def dados(slug: str) -> dict:
    v = R.get(_k(slug))
    return json.loads(v) if v else {}


def conectado(slug: str) -> bool:
    return bool(dados(slug).get("refresh_token"))


def _salvar(slug: str, d: dict):
    R.set(_k(slug), json.dumps(d, ensure_ascii=False))


def desconectar(slug: str):
    R.delete(_k(slug), _k(slug, "cache"))


def url_autorizacao(retorno: str, estado: str) -> str:
    return AUTH_URL + "?" + urlencode({"client_id": _cid(), "redirect_uri": retorno, "response_type": "code",
                                       "scope": ESCOPOS, "access_type": "offline", "prompt": "consent",
                                       "include_granted_scopes": "true", "state": estado})


FALTOU_AGENDA = ("faltou marcar a permissão da agenda. Clique em Integrar de novo e, na tela do Google, "
                 "marque a caixa da agenda (ou Selecionar tudo).")


def trocar_codigo(slug: str, codigo: str, retorno: str) -> str:
    """'' se conectou; senão o erro."""
    try:
        r = httpx.post(TOKEN_URL, data={"code": codigo, "client_id": _cid(),
                                        "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
                                        "redirect_uri": retorno, "grant_type": "authorization_code"}, timeout=15)
        t = r.json()
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    if r.status_code >= 300 or not t.get("refresh_token"):
        return t.get("error_description") or t.get("error") or f"resposta {r.status_code}"
    if "scope" in t and "calendar" not in t["scope"]:      # a caixa da agenda vem desmarcada na tela do Google
        return FALTOU_AGENDA
    email = ""
    try:
        u = httpx.get("https://www.googleapis.com/oauth2/v3/userinfo",
                      headers={"Authorization": f"Bearer {t['access_token']}"}, timeout=10).json()
        email = u.get("email", "")
    except Exception:
        pass
    _salvar(slug, {"refresh_token": t["refresh_token"], "access_token": t.get("access_token", ""),
                   "expira": time.time() + int(t.get("expires_in", 3500)) - 60, "calendario": "primary",
                   "prof_id": "", "email": email, "conectado_em": datetime.now(BR).isoformat(timespec="seconds")})
    R.delete(_k(slug, "cache"))
    return ""


def escolher_prof(slug: str, prof_id: str):
    d = dados(slug)
    if d:
        d["prof_id"] = prof_id
        _salvar(slug, d)


def _token(slug: str) -> str:
    d = dados(slug)
    if not d.get("refresh_token"):
        return ""
    if d.get("access_token") and d.get("expira", 0) > time.time():
        return d["access_token"]
    r = httpx.post(TOKEN_URL, data={"refresh_token": d["refresh_token"], "client_id": _cid(),
                                    "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
                                    "grant_type": "refresh_token"}, timeout=15)
    t = r.json()
    if r.status_code >= 300 or not t.get("access_token"):
        print(f"GOOGLE {slug} token: {r.status_code} {str(t)[:200]}")
        if t.get("error") == "invalid_grant":       # o dono tirou o acesso no Google
            d["erro"] = "O Google recusou o acesso. Conecte de novo."
            d["refresh_token"] = ""
            _salvar(slug, d)
        return ""
    d.update({"access_token": t["access_token"], "expira": time.time() + int(t.get("expires_in", 3500)) - 60})
    _salvar(slug, d)
    return d["access_token"]


def _api(slug: str, metodo: str, caminho: str, **kw):
    tk = _token(slug)
    if not tk:
        return None
    r = httpx.request(metodo, API + caminho, headers={"Authorization": f"Bearer {tk}"}, timeout=10, **kw)
    if r.status_code >= 300 and r.status_code != 410:
        print(f"GOOGLE {slug} {metodo} {caminho}: {r.status_code} {r.text[:200]}")
        if r.status_code == 403 and "insufficient" in r.text.lower():   # conectou sem a permissao da agenda
            d = dados(slug)
            d.update({"refresh_token": "", "access_token": "", "erro": "O Google Agenda não foi conectado: " + FALTOU_AGENDA})
            _salvar(slug, d)
        return None
    return r.json() if r.content else {}


def _cal(slug: str) -> str:
    return dados(slug).get("calendario") or "primary"


# ---------- Google -> nossa agenda ----------
def _eventos(slug: str, dia: date) -> list:
    """Eventos (de outras fontes) dos próximos dias, em cache por 2 minutos."""
    v = R.get(_k(slug, "cache"))
    if v:
        c = json.loads(v)
        if c["de"] <= dia.isoformat() <= c["ate"] and time.time() - c["em"] < CACHE_SEG:
            return c["eventos"]
    de, ate = dia, dia + timedelta(days=JANELA_DIAS)
    out, pagina = [], None
    while True:
        params = {"timeMin": datetime.combine(de, datetime.min.time(), BR).isoformat(),
                  "timeMax": datetime.combine(ate + timedelta(days=1), datetime.min.time(), BR).isoformat(),
                  "singleEvents": "true", "maxResults": 250, "orderBy": "startTime"}
        if pagina:
            params["pageToken"] = pagina
        d = _api(slug, "GET", f"/calendars/{_cal(slug)}/events", params=params)
        if d is None:
            return []
        for e in d.get("items", []):
            if e.get("status") == "cancelled" or e.get("transparency") == "transparent":
                continue
            if ((e.get("extendedProperties") or {}).get("private") or {}).get("aga_id"):
                continue          # evento que a gente mesmo criou: a consulta ja esta na nossa agenda
            ini, fim = e.get("start", {}), e.get("end", {})
            if ini.get("dateTime"):
                out.append({"ini": ini["dateTime"], "fim": fim.get("dateTime", ini["dateTime"])})
            elif ini.get("date"):
                out.append({"ini": ini["date"], "fim": fim.get("date", ini["date"]), "dia_todo": True})
        pagina = d.get("nextPageToken")
        if not pagina:
            break
    R.set(_k(slug, "cache"), json.dumps({"de": de.isoformat(), "ate": ate.isoformat(), "em": time.time(), "eventos": out}))
    return out


def ocupados(slug: str, dia: date, prof_id: str) -> list:
    """[(ini, fim)] em minutos, do Google, nesse dia. Vazio se não conectado ou se não vale para este profissional."""
    d = dados(slug)
    if not d.get("refresh_token") or (d.get("prof_id") and d["prof_id"] != prof_id):
        return []
    try:
        eventos = _eventos(slug, dia)
    except Exception as e:
        print(f"GOOGLE {slug} eventos: {e}")
        return []
    out = []
    ini_dia = datetime.combine(dia, datetime.min.time(), BR)
    fim_dia = ini_dia + timedelta(days=1)
    for e in eventos:
        if e.get("dia_todo"):
            if date.fromisoformat(e["ini"]) <= dia < date.fromisoformat(e["fim"]):
                out.append((0, 24 * 60))
            continue
        a = datetime.fromisoformat(e["ini"]).astimezone(BR)
        b = datetime.fromisoformat(e["fim"]).astimezone(BR)
        if b <= ini_dia or a >= fim_dia:
            continue
        a, b = max(a, ini_dia), min(b, fim_dia)
        out.append((int((a - ini_dia).total_seconds() // 60), int((b - ini_dia).total_seconds() // 60)))
    return out


# ---------- nossa agenda -> Google ----------
def _corpo(it: dict) -> dict:
    ini = datetime.fromisoformat(f"{it['data']}T{it['inicio']}:00").replace(tzinfo=BR)
    fim = datetime.fromisoformat(f"{it['data']}T{it['fim']}:00").replace(tzinfo=BR)
    desc = "\n".join(x for x in (f"Paciente: {it.get('paciente') or '-'}", f"WhatsApp: {it.get('tel') or '-'}",
                                 f"Convênio: {it.get('convenio') or '-'}", it.get("obs") or "",
                                 "Marcado pela agenda da a gente assume.") if x)
    return {"summary": f"{it.get('paciente') or 'Consulta'} · {it.get('prof_nome', '')}".strip(" ·"),
            "description": desc, "start": {"dateTime": ini.isoformat(), "timeZone": "America/Sao_Paulo"},
            "end": {"dateTime": fim.isoformat(), "timeZone": "America/Sao_Paulo"},
            "extendedProperties": {"private": {"aga_id": it["id"]}}}


def sincronizar(slug: str, it: dict) -> str:
    """Cria, muda ou apaga o evento da consulta no Google. Devolve o id do evento ('' se apagou ou falhou)."""
    if it.get("sim") or it.get("tipo") != "consulta" or not conectado(slug):
        return it.get("google_id", "")
    try:
        gid = it.get("google_id", "")
        if it.get("status") == "cancelada":
            if gid:
                _api(slug, "DELETE", f"/calendars/{_cal(slug)}/events/{gid}")
            return ""
        if gid:
            d = _api(slug, "PATCH", f"/calendars/{_cal(slug)}/events/{gid}", json=_corpo(it))
            if d is not None:
                return d.get("id", gid)
        d = _api(slug, "POST", f"/calendars/{_cal(slug)}/events", json=_corpo(it))
        return (d or {}).get("id", "")
    except Exception as e:
        print(f"GOOGLE {slug} sincronizar {it.get('id')}: {e}")
        return it.get("google_id", "")
