"""
Freio dos envios que o sistema começa sozinho pelo número de vendas (isca, toque de 24h e nutrição).

- Isca: fila + limite por dia (padrão 10), só no horário de funcionamento do lead.
- Todos eles dividem a mesma "vez": depois de cada envio, um intervalo sorteado (padrão 5 a 15 min)
  até o próximo. Assim nunca saem dois seguidos, nem na segunda de manhã, quando os toques se acumulam.
- Pausa: para tudo de uma vez. Liga sozinha quando uma isca não sai (WhatsApp caiu, por exemplo).

Respostas a quem escreveu não passam por aqui: saem na hora.
"""
import json
import random
import re
import unicodedata

R = None

CONFIG_KEY = "config:envio_iscas"          # "Zerar banco" não apaga config:*
FILA_KEY   = "iscas:fila"                  # zset telefone -> hora em que entrou
VEZ_KEY    = "iscas:vez"                   # existe enquanto o intervalo não passou
PAUSA_KEY  = "iscas:pausa"                 # texto com o motivo
DIA_PREFIX = "iscas:dia:"                  # iscas:dia:AAAA-MM-DD -> quantas saíram (hora de Brasília)

PADRAO = {"limite_dia": 10, "min_minutos": 5, "max_minutos": 15}
LIMITE_MAXIMO = 50


def usar_redis(r):
    global R
    R = r


# ---------- ajustes ----------
def config() -> dict:
    try:
        salvo = json.loads(R.get(CONFIG_KEY) or "{}")
    except ValueError:
        salvo = {}
    return {**PADRAO, **{k: int(v) for k, v in salvo.items() if k in PADRAO}}


def salvar_config(limite_dia: int, min_minutos: int, max_minutos: int) -> dict:
    """Intervalo de no mínimo 2 minutos e sempre com sorteio (o maior fica pelo menos 2 min acima do menor)."""
    mn = min(max(int(min_minutos), 2), 120)
    c = {"limite_dia": min(max(int(limite_dia), 0), LIMITE_MAXIMO),
         "min_minutos": mn, "max_minutos": min(max(int(max_minutos), mn + 2), 240)}
    R.set(CONFIG_KEY, json.dumps(c))
    return c


# ---------- limite do dia ----------
def enviadas_no_dia(dia) -> int:
    return int(R.get(f"{DIA_PREFIX}{dia.isoformat()}") or 0)


def contar(dia):
    k = f"{DIA_PREFIX}{dia.isoformat()}"
    R.incr(k)
    R.expire(k, 90 * 86400)


# ---------- intervalo ----------
def pegar_vez() -> bool:
    """True se já pode mandar; na mesma operação começa o próximo intervalo (vale mesmo com dois servidores no ar)."""
    c = config()
    return bool(R.set(VEZ_KEY, "1", nx=True, ex=random.randint(c["min_minutos"] * 60, c["max_minutos"] * 60)))


def segundos_ate_a_vez() -> int:
    return max(0, R.ttl(VEZ_KEY))


# ---------- pausa ----------
def pausa() -> str:
    return R.get(PAUSA_KEY) or ""


def pausar(motivo: str):
    R.set(PAUSA_KEY, motivo[:200])


def retomar():
    R.delete(PAUSA_KEY)


# ---------- fila ----------
def entrar_na_fila(tel: str, ordem: float):
    R.zadd(FILA_KEY, {tel: ordem}, nx=True)


def sair_da_fila(tel: str) -> bool:
    return bool(R.zrem(FILA_KEY, tel))


def fila() -> list:
    return R.zrange(FILA_KEY, 0, -1)


# ---------- horario de funcionamento do lead (texto do Google Maps ou digitado no painel) ----------
_DIAS = ["seg", "ter", "qua", "qui", "sex", "sab", "dom"]
_DIA = r"(seg(?:unda)?|ter(?:ca)?|qua(?:rta)?|qui(?:nta)?|sex(?:ta)?|sab(?:ado)?|dom(?:ingo)?)(?:-?\s?feira)?s?\b"
_HORA = r"(\d{1,2})(?:[:h](\d{2})|h(?:s|rs)?)?"
_RE_TOKENS = re.compile(
    rf"\b{_DIA}\s*(?:a|ate|-)\s*{_DIA}"                 # seg a sex
    rf"|\b{_DIA}"                                       # sab
    rf"|\b{_HORA}\s*(?:-|as|a|ate)\s*{_HORA}(?!\d)"     # 08:00-18:00, 8h as 18h
    r"|(\b24 ?h(?:oras)?\b)"
    r"|(todos os dias|diariamente)"
    r"|(\bfechad[oa]\b)")


def semana_do_lead(texto: str) -> dict | None:
    """'seg a sex 09:00–19:00 | sáb 09:00–15:00 | dom fechado' -> {0: [(540, 1140)], ..., 5: [(540, 900)]}.
    None quando não dá para entender (aí vale só o horário comercial geral)."""
    t = unicodedata.normalize("NFD", (texto or "").lower().replace("ç", "c"))
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[‐-―−]", "-", t)
    semana, dias, ja_teve_hora = {}, [], False
    for m in _RE_TOKENS.finditer(t):
        d1, d2, d, h1, m1, h2, m2, dia_todo, todos, fechado = m.groups()
        if d1 or d or todos:
            if ja_teve_hora or todos:
                dias, ja_teve_hora = [], False
            if todos:
                dias = list(range(7))
            elif d1:
                a, b = _DIAS.index(d1[:3]), _DIAS.index(d2[:3])
                dias += [(a + i) % 7 for i in range((b - a) % 7 + 1)]
            else:
                dias.append(_DIAS.index(d[:3]))
            continue
        if fechado:
            ja_teve_hora = True                # os dias citados ficam sem horario
            continue
        if not dias:
            return None
        if dia_todo:
            ini, fim = 0, 1440
        else:
            ini, fim = int(h1) * 60 + int(m1 or 0), int(h2) * 60 + int(m2 or 0)
            if ini >= 1440 or fim > 1440:
                return None
            if fim <= ini:
                fim = 1440
        ja_teve_hora = True
        for x in dias:
            semana.setdefault(x, []).append((ini, fim))
    return semana or None


def aberto(horario: str, quando) -> bool:
    semana = semana_do_lead(horario)
    if semana is None:
        return True
    t = quando.hour * 60 + quando.minute
    return any(a <= t < b for a, b in semana.get(quando.weekday(), []))
