import os
import io
import asyncio
import json
import logging
import re
import secrets
import httpx
import redis
from fastapi import FastAPI, Request, Depends, HTTPException, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from anthropic import Anthropic
from datetime import datetime, timedelta

# ============================================================
# CONFIGURACAO
# ============================================================
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
ZAPI_INSTANCE_ID  = os.environ.get("ZAPI_INSTANCE_ID")
ZAPI_TOKEN        = os.environ.get("ZAPI_TOKEN")
ZAPI_CLIENT_TOKEN = os.environ.get("ZAPI_CLIENT_TOKEN")
REDIS_URL         = os.environ.get("REDIS_URL")
ADMIN_USER        = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS        = os.environ.get("ADMIN_PASS", "admin123")
BASE_URL          = os.environ.get("BASE_URL", "https://SEU-DOMINIO.up.railway.app")
AGENT_NAME        = os.environ.get("AGENT_NAME", "a gente assume")
AGENT_MODEL       = os.environ.get("AGENT_MODEL", "claude-haiku-4-5-20251001")
GROQ_API_KEY      = os.environ.get("GROQ_API_KEY")

client   = Anthropic(api_key=ANTHROPIC_API_KEY)
app      = FastAPI()
security = HTTPBasic()

# Area da clinica (login por clinica, painel, atendimento de pacientes) — ver clinicas.py
from clinicas import router as clinicas_router
app.include_router(clinicas_router)
from admin_nichos import router as nichos_router
app.include_router(nichos_router)
from biblioteca import router as biblioteca_router
app.include_router(biblioteca_router)
from painel_google import router as google_router
app.include_router(google_router)

# ============================================================
# REDIS
# ============================================================
r = redis.from_url(REDIS_URL, decode_responses=True)

# Provedor de WhatsApp do numero principal (Z-API padrao, Evolution por variavel) — ver whatsapp_provedor.py
import whatsapp_provedor as WA
WA.usar_redis(r)

# Limite por dia, intervalo e fila das iscas (numero de vendas) — ver envio_iscas.py
import envio_iscas as EI
EI.usar_redis(r)


# ============================================================
# REGISTROS (logs): sem codigo de entrada nem chave
# ============================================================
_RE_SEGREDO_URL = re.compile(r"([?&](?:token|t|codigo)=)[^&\s]+|(/webhook/clinica/[^/\s]+/)[^/?\s]+")


class SemSegredoNoLog(logging.Filter):
    """O registro de acessos do servidor escreve o endereco inteiro: esconde a chave dos webhooks e o link do codigo."""
    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(
                _RE_SEGREDO_URL.sub(lambda m: (m.group(1) or m.group(2)) + "***", a) if isinstance(a, str) else a
                for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(SemSegredoNoLog())

# ============================================================
# AUTENTICACAO ADMIN
# ============================================================
def verificar_admin(credentials: HTTPBasicCredentials = Depends(security)):
    usuario_ok = secrets.compare_digest(credentials.username.encode(), ADMIN_USER.encode())
    senha_ok   = secrets.compare_digest(credentials.password.encode(), ADMIN_PASS.encode())
    if not (usuario_ok and senha_ok):
        raise HTTPException(
            status_code=401,
            detail="Acesso negado",
            headers={"WWW-Authenticate": "Basic"}
        )
    return credentials.username

# ============================================================
# PROMPT — salvo no Redis, editavel pelo painel
# ============================================================
PROMPT_KEY = "config:agent_prompt"

def prompt_antigo() -> str:
    """Prompt principal de antes das 3 partes do Francisco. Fora de uso desde 28/12/2026: ninguem responde com ele.
    Fica guardado so para consulta em /admin/prompt."""
    return r.get(PROMPT_KEY) or ""

# ============================================================
# ARQUIVOS DE REFERENCIA
# ============================================================
ARQUIVO_PREFIX = "config:arquivo:"

def listar_arquivos() -> list:
    chaves = r.keys(f"{ARQUIVO_PREFIX}*")
    arquivos = []
    for chave in sorted(chaves):
        nome = chave.replace(ARQUIVO_PREFIX, "")
        tamanho = len(r.get(chave) or "")
        arquivos.append({"nome": nome, "tamanho": tamanho})
    return arquivos

def obter_arquivo(nome: str) -> str | None:
    return r.get(f"{ARQUIVO_PREFIX}{nome}")

def salvar_arquivo(nome: str, conteudo: str):
    r.set(f"{ARQUIVO_PREFIX}{nome}", conteudo[:20000])

def apagar_arquivo(nome: str):
    r.delete(f"{ARQUIVO_PREFIX}{nome}")

def injetar_arquivos_no_prompt(prompt: str) -> str:
    referencias = re.findall(r'\[([a-zA-Z0-9_\-]+)\]', prompt)
    for nome in referencias:
        if nome.startswith(NICHO_ARQUIVO_PREFIX):
            continue  # arquivos de nicho: so o do nicho do usuario e carregado (ver chamar_claude)
        conteudo = obter_arquivo(nome)
        if conteudo:
            prompt = prompt.replace(f"[{nome}]", f"\n\n=== CONTEUDO DE '{nome}' ===\n{conteudo}\n=== FIM DE '{nome}' ===\n")
    return prompt

# ============================================================
# ASSINATURAS
# ============================================================
ASSINATURA_PREFIX  = "assinatura:"
CONSULTA_PREFIX    = "consulta:"
AGENDAMENTO_PREFIX = "agendamento:"
BLOQUEIO_PREFIX    = "bloqueio:"
CONFIG_AGENDA_KEY  = "config:agenda"

VALOR_CONSULTA     = 350.00
DURACAO_CONSULTA   = 45  # minutos

HORARIOS_PADRAO = ["08:00","09:00","10:00","11:00","14:00","15:00","16:00","17:00","18:00"]
DIAS_SEMANA_UTEIS = [0,1,2,3,4]  # segunda a sexta

# ============================================================
# AGENDA — configuracao
# ============================================================

def obter_config_agenda() -> dict:
    dados = r.get(CONFIG_AGENDA_KEY)
    if not dados:
        return {"horarios": HORARIOS_PADRAO, "dias_uteis": DIAS_SEMANA_UTEIS, "valor": VALOR_CONSULTA}
    return json.loads(dados)

def salvar_config_agenda(config: dict):
    r.set(CONFIG_AGENDA_KEY, json.dumps(config))

# ============================================================
# AGENDA — agendamentos
# ============================================================

def criar_agendamento_id(data: str, hora: str) -> str:
    """Gera chave unica: data_hora ex: 2026-03-10_14:00"""
    return f"{data}_{hora}"

def obter_agendamento(ag_id: str) -> dict | None:
    dados = r.get(f"{AGENDAMENTO_PREFIX}{ag_id}")
    return json.loads(dados) if dados else None

def salvar_agendamento(ag: dict):
    ag_id = criar_agendamento_id(ag["data"], ag["hora"])
    r.set(f"{AGENDAMENTO_PREFIX}{ag_id}", json.dumps(ag))

def cancelar_agendamento(ag_id: str):
    dados = r.get(f"{AGENDAMENTO_PREFIX}{ag_id}")
    if dados:
        ag = json.loads(dados)
        ag["status"] = "cancelado"
        r.set(f"{AGENDAMENTO_PREFIX}{ag_id}", json.dumps(ag))

def apagar_agendamento(ag_id: str):
    r.delete(f"{AGENDAMENTO_PREFIX}{ag_id}")

def listar_agendamentos(apenas_futuros: bool = False) -> list:
    chaves = r.keys(f"{AGENDAMENTO_PREFIX}*")
    resultado = []
    hoje = datetime.now().date()
    for chave in sorted(chaves):
        dados = json.loads(r.get(chave) or "{}")
        if apenas_futuros:
            try:
                data_ag = datetime.strptime(dados.get("data",""), "%Y-%m-%d").date()
                if data_ag < hoje:
                    continue
            except Exception:
                pass
        resultado.append(dados)
    return sorted(resultado, key=lambda x: (x.get("data",""), x.get("hora","")))

def bloquear_horario(data: str, hora: str):
    r.set(f"{BLOQUEIO_PREFIX}{data}_{hora}", "1")

def desbloquear_horario(data: str, hora: str):
    r.delete(f"{BLOQUEIO_PREFIX}{data}_{hora}")

def bloquear_dia(data: str):
    r.set(f"{BLOQUEIO_PREFIX}{data}_dia", "1")

def desbloquear_dia(data: str):
    r.delete(f"{BLOQUEIO_PREFIX}{data}_dia")

def obter_assinatura(telefone: str) -> dict:
    dados = r.get(f"{ASSINATURA_PREFIX}{telefone}")
    if not dados:
        return {"status": "freemium", "plano": "freemium", "telefone": telefone}
    return json.loads(dados)

def salvar_assinatura(telefone: str, dados: dict):
    r.set(f"{ASSINATURA_PREFIX}{telefone}", json.dumps(dados))

def eh_premium(telefone: str) -> bool:
    assinatura = obter_assinatura(telefone)
    if assinatura.get("status") != "ativo":
        return False
    # Verifica vencimento se existir
    expira = assinatura.get("expira")
    if expira:
        try:
            if datetime.fromisoformat(expira) < datetime.now():
                return False
        except Exception:
            pass
    return True

def listar_assinaturas() -> list:
    chaves = r.keys(f"{ASSINATURA_PREFIX}*")
    resultado = []
    for chave in sorted(chaves):
        dados = json.loads(r.get(chave) or "{}")
        resultado.append(dados)
    return resultado

def listar_consultas() -> list:
    chaves = r.keys(f"{CONSULTA_PREFIX}*")
    resultado = []
    for chave in sorted(chaves):
        dados = json.loads(r.get(chave) or "{}")
        resultado.append(dados)
    return resultado

def marcar_consulta_atendida(telefone: str):
    dados = json.loads(r.get(f"{CONSULTA_PREFIX}{telefone}") or "{}")
    dados["atendido"] = True
    r.set(f"{CONSULTA_PREFIX}{telefone}", json.dumps(dados))

# ============================================================
# HISTORICO COM REDIS
# ============================================================
HISTORICO_LIMITE = 40

def obter_historico(telefone: str) -> list:
    dados = r.get(f"historico:{telefone}")
    if not dados:
        return []
    return json.loads(dados)[-HISTORICO_LIMITE:]

def salvar_historico(telefone: str, historico: list):
    r.set(f"historico:{telefone}", json.dumps(historico))

def salvar_mensagem(telefone: str, role: str, conteudo: str):
    historico = obter_historico(telefone)
    historico.append({"role": role, "content": conteudo})
    salvar_historico(telefone, historico)

# ============================================================
# NICHO POR USUARIO + CONSUMO DE TOKENS
# ============================================================
NICHO_PREFIX         = "nicho:"
TOKENS_PREFIX        = "tokens:"
NICHO_ARQUIVO_PREFIX = "nicho_"   # arquivos de nicho comecam com este prefixo

# Precos em USD por 1 milhao de tokens e cotacao — ajuste pelas variaveis no Railway
PRECO_IN_USD  = float(os.environ.get("PRECO_IN_USD_POR_MTOK", "1.00"))
PRECO_OUT_USD = float(os.environ.get("PRECO_OUT_USD_POR_MTOK", "5.00"))
USD_BRL       = float(os.environ.get("USD_BRL", "5.50"))


def obter_nicho(telefone: str) -> str | None:
    return r.get(f"{NICHO_PREFIX}{telefone}")


def salvar_nicho(telefone: str, nicho: str):
    r.set(f"{NICHO_PREFIX}{telefone}", nicho)


def listar_nichos_disponiveis() -> dict:
    """Retorna {nicho_<id>: primeira_linha} so dos nichos cadastrados em /admin/nichos que tem Parte 2.
    Arquivo nicho_* solto (sem nicho cadastrado) e ignorado."""
    import nichos as NI
    resultado = {}
    for n in NI.listar_nichos():
        nome = f"{NICHO_ARQUIVO_PREFIX}{n['id']}"
        conteudo = obter_arquivo(nome) or ""
        if conteudo.strip():
            resultado[nome] = conteudo.strip().split("\n")[0][:120]
    return resultado


def registrar_tokens(telefone: str, usage):
    """Soma o consumo desta chamada ao usuario e ao total geral."""
    try:
        entrada = int(getattr(usage, "input_tokens", 0) or 0)
        saida   = int(getattr(usage, "output_tokens", 0) or 0)
        for chave in (f"{TOKENS_PREFIX}{telefone}", f"{TOKENS_PREFIX}total"):
            r.hincrby(chave, "entrada", entrada)
            r.hincrby(chave, "saida", saida)
            r.hincrby(chave, "chamadas", 1)
    except Exception as e:
        print(f"ERRO ao registrar tokens: {e}")


def calcular_custo_brl(entrada: int, saida: int) -> float:
    usd = (entrada * PRECO_IN_USD + saida * PRECO_OUT_USD) / 1_000_000
    return usd * USD_BRL


def obter_tokens(telefone: str) -> dict:
    d = r.hgetall(f"{TOKENS_PREFIX}{telefone}") or {}
    entrada  = int(d.get("entrada", 0))
    saida    = int(d.get("saida", 0))
    chamadas = int(d.get("chamadas", 0))
    return {
        "entrada": entrada, "saida": saida, "chamadas": chamadas,
        "total": entrada + saida,
        "custo_brl": calcular_custo_brl(entrada, saida),
    }


def fmt_tokens(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def fmt_brl(valor: float) -> str:
    casas = 2 if valor >= 0.01 else 4
    return "R$ " + f"{valor:.{casas}f}".replace(".", ",")


def nicho_badge_html(nicho: str | None) -> str:
    if not nicho:
        return '<span class="badge badge-freemium">sem nicho</span>'
    nome = nicho[len(NICHO_ARQUIVO_PREFIX):] if nicho.startswith(NICHO_ARQUIVO_PREFIX) else nicho
    return f'<span class="badge badge-ativo">{nome.replace("_", " ")}</span>'


def classificar_nicho(telefone: str, mensagem: str) -> str | None:
    """Pergunta ao modelo (chamada curta) qual nicho a mensagem representa.
    Retorna o nome do arquivo do nicho ou None."""
    nichos = listar_nichos_disponiveis()
    if not nichos:
        return None
    lista = "\n".join(f"- {nome}: {desc}" for nome, desc in nichos.items())
    resp = client.messages.create(
        model=AGENT_MODEL,
        max_tokens=30,
        temperature=0,
        system=(
            "Voce classifica a area de atuacao profissional que a pessoa informou. "
            "Responda SOMENTE com o nome exato de UM item da lista abaixo, ou NENHUM se a "
            "mensagem nao informar uma area que corresponda claramente a um item "
            "(por exemplo, cumprimentos, perguntas ou areas muito amplas como apenas 'advogado'). "
            "Nao escreva mais nada.\n\nLISTA:\n" + lista
        ),
        messages=[{"role": "user", "content": mensagem[:500]}],
    )
    registrar_tokens(telefone, resp.usage)
    escolha = resp.content[0].text.strip().lower().strip("`'\" .")
    return escolha if escolha in nichos else None


# ============================================================
# LEADS (prospeccao) — importacao em lote, botao "Oi" e medicao da demora
# ============================================================
from html import escape as esc
from urllib.parse import quote

LEAD_PREFIX         = "lead:"
CONTATO_PEND_PREFIX = "contato_pendente:"
DEMORA_PREFIX       = "demora:"
LEAD_INFO_PREFIX    = "lead_info:"
OI_TEXTO_PADRAO     = "Oi, boa tarde! Vocês fazem clareamento dental? Queria saber quanto custa e se tem vaga essa semana"
# Por nicho: isca, perguntas extras e primeira resposta vem do cadastro em /admin/nichos (nichos.textos_prospeccao).
# As constantes de dentistas ficam como referencia (iguais a nichos.PROSPECCAO_DENTISTAS).
DEMORA_LIMITE_MIN   = float(os.environ.get("DEMORA_LIMITE_MIN", "5"))


def agora_brasilia() -> datetime:
    """Data e hora de Brasilia (o servidor roda em UTC)."""
    from datetime import timezone
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Sao_Paulo"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-3)))


def obter_oi_texto(nid: str | None = None) -> str:
    import nichos as NI
    return NI.textos_prospeccao(nid)["isca"]


def _nicho_pelas_palavras(texto: str) -> str | None:
    """Arquivo do nicho cujo nome aparece no texto ("sou dentista" -> nicho_dentistas), sem gastar IA."""
    import nichos as NI
    def palavras(t):
        return {w.rstrip("s") for w in re.sub(r"[^a-z0-9]+", " ", _sem_acento(t or "")).split() if len(w) >= 4}
    alvo = palavras(texto)
    achados = [nome for nome in (listar_nichos_disponiveis() if alvo else {})
               if alvo & (palavras(nome[len(NICHO_ARQUIVO_PREFIX):])
                          | palavras((NI.obter_nicho(nome[len(NICHO_ARQUIVO_PREFIX):]) or {}).get("nome")))]
    return achados[0] if achados else None


def nicho_do_lead(lead: dict) -> str:
    """Id do nicho cadastrado que bate com o nicho digitado na importacao (sem IA). Sem acerto: dentistas."""
    import nichos as NI
    nome = _nicho_pelas_palavras(lead.get("nicho_texto") or "")
    return nome[len(NICHO_ARQUIVO_PREFIX):] if nome else NI.NICHO_PADRAO


def _tp(fl: dict | None) -> dict:
    import nichos as NI
    return NI.textos_prospeccao((fl or {}).get("nicho"))


def _no_nicho(txt: str, t: dict) -> str:
    """Textos fixos da Parte 2 falam de paciente e Clinica AGA: troca pelo cliente e pelo negocio ficticio do nicho."""
    if t["ficticio"] != "Clínica AGA":
        txt = txt.replace("outra clínica", "outro lugar")
    return txt.replace("Clínica AGA", t["ficticio"]).replace("paciente", t["cliente"])


def normalizar_telefone(valor) -> str | None:
    d = re.sub(r"\D", "", valor or "")
    if len(d) in (10, 11):
        d = "55" + d
    if len(d) < 12 or len(d) > 15:
        return None
    return d


def variantes_telefone(tel: str) -> set:
    """O WhatsApp as vezes manda o numero sem o 9 extra. Considera as duas formas."""
    v = {tel}
    if tel.startswith("55"):
        resto = tel[2:]
        if len(resto) == 10:
            v.add("55" + resto[:2] + "9" + resto[2:])
        elif len(resto) == 11 and resto[2] == "9":
            v.add("55" + resto[:2] + resto[3:])
    return v


def obter_lead(tel: str) -> dict | None:
    for v in variantes_telefone(tel):
        dados = r.get(f"{LEAD_PREFIX}{v}")
        if dados:
            return json.loads(dados)
    return None


def salvar_lead(lead: dict):
    r.set(f"{LEAD_PREFIX}{lead['telefone']}", json.dumps(lead))


def apagar_lead(tel: str):
    for v in variantes_telefone(tel):
        r.delete(f"{LEAD_PREFIX}{v}")


def listar_leads() -> list:
    leads = []
    for chave in r.keys(f"{LEAD_PREFIX}*"):
        try:
            leads.append(json.loads(r.get(chave) or "{}"))
        except Exception:
            pass
    return sorted(leads, key=lambda l: l.get("importado_em", ""))


def _sem_acento(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFD", t or "")
    return "".join(c for c in t if unicodedata.category(c) != "Mn").lower()


def importar_leads(texto: str) -> dict:
    """Cada linha aceita:
       numero
       nome numero
       nome ; numero ; nicho      (separadores: ; | , ou tab; numero pode vir em qualquer posicao)"""
    res = {"importados": 0, "duplicados": 0, "invalidos": 0}
    for linha in (texto or "").splitlines():
        linha = linha.strip()
        if not linha:
            continue
        nome, nicho_txt, tel = "", "", None
        if re.search(r"[;|\t,]", linha):
            campos = [c.strip() for c in re.split(r"[;|\t,]", linha) if c.strip()]
            outros = []
            for c in campos:
                if tel is None and re.fullmatch(r"\+?\(?\d[\d\s().\-]{8,}\d", c):
                    tel = normalizar_telefone(c)
                else:
                    outros.append(c)
            if tel:
                nome = outros[0] if outros else ""
                nicho_txt = outros[1] if len(outros) > 1 else ""
        else:
            m = re.search(r"\+?\(?\d[\d\s().\-]{8,}\d", linha)
            tel = normalizar_telefone(m.group(0)) if m else None
            if tel:
                nome = (linha[:m.start()] + " " + linha[m.end():]).strip(" ,;:|-\t()")
        if not tel:
            res["invalidos"] += 1
            continue
        resultado = adicionar_lead(nome, tel, nicho_txt)
        res[{"ok": "importados", "duplicado": "duplicados"}.get(resultado, "invalidos")] += 1
    return res


# ------------------------------------------------------------
# FUNIL DE VENDAS e ORIGEM DO CONTATO (LGPD)
#   funil:<tel>        status atual, historico de mudancas e origem do contato.
#                      Sobrevive a resposta do lead (o lead:<tel> e apagado quando ele responde).
#   nao_contatar:<tel> quem disse "nao quero": bloqueio permanente de envio. Nao e apagado
#                      por "Zerar banco" nem por "Apagar conversa"; so pelo botao "Desbloquear".
# ------------------------------------------------------------
FUNIL_PREFIX       = "funil:"
NAO_CONTATAR_PREFIX = "nao_contatar:"
FUNIL_STATUS = {            # status: (rotulo no painel, classe do badge)
    "pendente":  ("Pendente", "badge-freemium"),
    "enviado":   ("Abordado", "badge-pendente"),
    "respondeu": ("Respondeu", "badge-premium"),
    "nao_quero": ("Não quero", "badge-inativo"),
    "testando":  ("Testando", "badge-premium"),
    "pagou":     ("Pagou", "badge-ativo"),
}
# status automaticos so andam para frente; os manuais (botoes do painel) podem ir para qualquer um
_FUNIL_ORDEM = {"pendente": 0, "enviado": 1, "respondeu": 2, "testando": 3, "pagou": 4, "nao_quero": 5}
ORIGEM_MAPS   = "Google Maps (perfil público da empresa)"
ORIGEM_MANUAL = "Importação manual no painel"
MSG_NAO_QUERO = "Tudo certo, a gente não vai mais te mandar mensagem. Obrigado pelo retorno."

# Pedido claro de saida, em qualquer momento da conversa. Mensagem inteira, sem acento nem pontuacao...
_FIM_EDUCADO = r"(?: (?:por favor|pf|pfv|obrigad[oa]|valeu|com isso))*"
_RE_SAIR_INTEIRA = re.compile(
    rf"^(?:pare|parar|para|parem|pode parar|podem parar|sair|quero sair|stop|remover|remova|descadastrar){_FIM_EDUCADO}$")
# ... ou trecho sem ambiguidade em qualquer parte da mensagem
_RE_SAIR_TRECHO = re.compile(
    r"\b(nao quero (?:mais )?receber|nao me mandem?|nao mandem? mais"
    r"|(?:pare|parem|para|parar) de (?:me )?(?:mandar|enviar|chamar)|nao me chamem? mais"
    r"|(?:tira|tire|tirem|tirar|remova|remove|remover|apague) (?:o )?meu (?:numero|contato|telefone)"
    r"|(?:me (?:tira|tire|tirem|remova|remove|removam|exclui|exclua)|(?:tira|tire) eu|(?:me )?(?:tirar|remover)|quero sair|sair)"
    r" (?:da|dessa|desta|de sua|da sua) lista(?! de espera)"
    r"|descadastr\w*|nao entrem? mais em contato)\b")
# Recusa: "nao, obrigado", "nao quero", "nao tenho interesse". Quase sempre e saida, mas no meio da
# demonstracao a pessoa faz papel de paciente e pode estar so recusando um horario (ver pediu_para_sair).
_RE_NAO_OBRIGADO = re.compile(
    r"^nao (?:muito )?obrigad[oa](?: (?:pel[oa] \w+|por enquanto|no momento|viu|mesmo|abracos?|ja (?:tenho|temos|uso|usamos)\b.*"
    r"|nao (?:quero|tenho interesse|temos interesse|preciso|precisamos)\b.*))?$")
_RE_RECUSA_INTEIRA = re.compile(rf"^(?:nao quero(?: mais)?|sem interesse){_FIM_EDUCADO}$")
_RE_SEM_INTERESSE = re.compile(
    r"\b(?:nao (?:tenho|temos) (?:nenhum )?interesse|nao (?:estou|estamos|to) interessad[oa]s?)\b")
# "nao tenho interesse em clareamento": na demonstracao, e o paciente falando do procedimento
_RE_SEM_INTERESSE_EM = re.compile(_RE_SEM_INTERESSE.pattern + r" (?:em|nesse|nessa|neste|nesta|na|no(?! momento)) ")
_RE_CUMPRIMENTO = re.compile(r"^(?:(?:oi|ola|bom dia|boa tarde|boa noite) )+")


def _linhas_limpas(texto: str) -> list:
    """A mensagem inteira e cada linha (mensagens seguidas chegam juntas, uma por linha), sem acento,
    pontuacao nem cumprimento no comeco."""
    out = []
    for parte in [texto or ""] + (texto or "").splitlines():
        t = " ".join(re.sub(r"[^a-z0-9 ]+", " ", _sem_acento(parte)).split())
        t = _RE_CUMPRIMENTO.sub("", t)
        if t and t not in out:
            out.append(t)
    return out


def _pedido_claro_de_saida(texto: str) -> bool:
    linhas = _linhas_limpas(texto)
    return any(_RE_SAIR_TRECHO.search(t) or (_RE_SAIR_INTEIRA.match(t) and (i == 0 or t != "para"))
               for i, t in enumerate(linhas))      # "para" numa linha solta costuma ser o comeco de outra frase


def _nao_obrigado(texto: str) -> bool:
    return any(_RE_NAO_OBRIGADO.match(t) for t in _linhas_limpas(texto))


def eh_nao_quero(texto: str) -> bool:
    """Reconhece as frases de saida e de recusa, sem olhar o momento da conversa."""
    return (_pedido_claro_de_saida(texto) or _nao_obrigado(texto)
            or any(_RE_RECUSA_INTEIRA.match(t) or _RE_SEM_INTERESSE.search(t) for t in _linhas_limpas(texto)))


def pediu_para_sair(tel: str, texto: str) -> bool:
    """Se a mensagem deve bloquear o numero para sempre. "Pare", "sair" e "me tira da lista" bloqueiam sempre.
    "Nao, obrigado", "nao quero" e "nao tenho interesse" tambem, menos:
    - depois que a demonstracao comecou de fato, em que a pessoa responde como paciente ("Posso reservar?"
      "Nao, obrigado"; "nao tenho interesse em clareamento, quero limpeza"). "Nao tenho interesse" sozinho bloqueia;
    - "nao, obrigado" depois da mensagem de conversao (costuma ser "nao tenho mais duvidas");
    - de quem ja esta testando ou pagou.
    Nesses casos o assistente responde normalmente e os lembretes automaticos param (ver marcar_lead_falou)."""
    if not eh_nao_quero(texto):
        return False
    if _pedido_claro_de_saida(texto):
        return True
    if (obter_funil(tel) or {}).get("status") in ("testando", "pagou"):
        return False
    _, fl = obter_flow(tel)
    fl = fl or {}
    if fl.get("nutricao"):                         # respondeu a um lembrete nosso, nao a uma pergunta da demonstracao
        return True
    if fl.get("fase") == "demo" and fl.get("trocas"):      # trocas: quantas vezes ja respondeu como a clinica
        linhas = _linhas_limpas(texto)
        return any(_RE_SEM_INTERESSE.search(t) or t.startswith("sem interesse") for t in linhas) \
            and not any(_RE_SEM_INTERESSE_EM.search(t) for t in linhas)
    return not (fl.get("fase") == "fim" and _nao_obrigado(texto))


def obter_funil(tel: str) -> dict | None:
    for v in variantes_telefone(tel):
        dados = r.get(f"{FUNIL_PREFIX}{v}")
        if dados:
            try:
                return json.loads(dados)
            except Exception:
                return None
    return None


def origem_do_lead(lead: dict, via: str = "") -> dict:
    """Registro de onde veio o contato (LGPD): fonte, link publico e quando foi coletado."""
    do_maps = bool(lead.get("maps_url") or lead.get("place_id") or lead.get("data_id")) or via == "api"
    o = {"fonte": ORIGEM_MAPS if do_maps else ORIGEM_MANUAL,
         "coletado_em": lead.get("coletado_em") or lead.get("importado_em") or datetime.now().isoformat()}
    if lead.get("maps_url"):
        o["link"] = lead["maps_url"]
    return o


def _funil_novo(tel: str) -> dict:
    """Cria o registro do funil a partir do lead (ou do que sobrou dele), para leads antigos."""
    lead = obter_lead(tel) or obter_lead_info(tel) or {}
    tel = lead.get("telefone") or tel
    st = lead.get("status") if lead.get("status") in FUNIL_STATUS else "pendente"
    em = lead.get("enviado_em") if st == "enviado" else lead.get("importado_em")
    return {"telefone": tel, "nome": lead.get("nome", ""), "cidade": lead.get("cidade", ""),
            "status": st, "historico": [{"status": st, "em": em or datetime.now().isoformat()}],
            "origem": origem_do_lead(lead)}


def salvar_funil(f: dict):
    r.set(f"{FUNIL_PREFIX}{f['telefone']}", json.dumps(f))


def mudar_status(tel: str, status: str, motivo: str = "", forcar: bool = False) -> dict:
    """Muda o status do funil e guarda a data. Sem forcar, so anda para frente
    (ex: uma resposta nova nao tira ninguem de 'pagou')."""
    if status not in FUNIL_STATUS:
        raise ValueError(status)
    f = obter_funil(tel) or _funil_novo(tel)
    atual = f.get("status", "pendente")
    if atual != status and (forcar or _FUNIL_ORDEM[status] > _FUNIL_ORDEM.get(atual, 0)):
        f["status"] = status
        item = {"status": status, "em": datetime.now().isoformat()}
        if motivo:
            item["motivo"] = motivo[:200]
        f.setdefault("historico", []).append(item)
        salvar_funil(f)
    elif not obter_funil(tel):
        salvar_funil(f)
    return f


def esta_bloqueado(tel: str) -> bool:
    return any(r.get(f"{NAO_CONTATAR_PREFIX}{v}") for v in variantes_telefone(tel))


def bloquear_contato(tel: str, motivo: str):
    """'Nao quero': nunca mais recebe mensagem iniciada pelo sistema (isca, toque de 24h)."""
    r.set(f"{NAO_CONTATAR_PREFIX}{tel}", json.dumps({"em": datetime.now().isoformat(), "motivo": motivo[:200]}))
    mudar_status(tel, "nao_quero", motivo, forcar=True)
    for v in variantes_telefone(tel):
        r.delete(f"{FLOW_PREFIX}{v}")          # para o toque de 24h


def desbloquear_contato(tel: str):
    for v in variantes_telefone(tel):
        r.delete(f"{NAO_CONTATAR_PREFIX}{v}")


# humano:<tel>  a equipe da a gente assume assumiu a conversa pelo painel: o assistente
#               nao responde nem manda toque ate alguem clicar em "Devolver ao assistente".
HUMANO_PREFIX = "humano:"


def em_humano(tel: str) -> dict | None:
    for v in variantes_telefone(tel):
        dados = r.get(f"{HUMANO_PREFIX}{v}")
        if dados:
            return json.loads(dados)
    return None


def assumir_conversa(tel: str, por: str = "admin"):
    r.set(f"{HUMANO_PREFIX}{tel}", json.dumps({"por": por, "em": datetime.now().isoformat(timespec="seconds")}))


def devolver_conversa(tel: str):
    for v in variantes_telefone(tel):
        r.delete(f"{HUMANO_PREFIX}{v}")


def eh_prospect(tel: str) -> bool:
    """Numero que veio da captacao (e nao um paciente de clinica, por exemplo)."""
    return bool(obter_funil(tel) or obter_lead(tel) or obter_lead_info(tel) or obter_flow(tel)[1])


def adicionar_lead(nome: str, tel: str, nicho_txt: str = "", extra: dict | None = None, via: str = "") -> str:
    """Cria um lead pendente. Devolve 'ok', 'duplicado' ou 'invalido' (inclui telefone fixo)."""
    resto = tel[2:] if tel.startswith("55") else tel
    if (len(resto) == 10 and resto[2] in "2345") or (len(resto) == 11 and resto[2] != "9"):
        return "invalido"   # telefone fixo nao recebe WhatsApp
    ja_usuario = any(r.get(f"historico:{v}") for v in variantes_telefone(tel))
    if obter_lead(tel) or ja_usuario or esta_bloqueado(tel):
        return "duplicado"   # quem disse "nao quero" nunca volta para a lista
    lead = {"telefone": tel, "nome": (nome or "")[:80], "nicho_texto": (nicho_txt or "")[:60],
            "status": "pendente", "importado_em": datetime.now().isoformat()}
    for k, v in (extra or {}).items():
        if v not in (None, ""):
            lead[k] = str(v)[:1000 if k == "maps_url" else 200]   # link do Maps inteiro: os IDs do Google ficam no fim
    lead["origem"] = origem_do_lead(lead, via)["fonte"]
    salvar_lead(lead)
    salvar_funil({"telefone": tel, "nome": lead["nome"], "cidade": lead.get("cidade", ""), "status": "pendente",
                  "historico": [{"status": "pendente", "em": lead["importado_em"]}],
                  "origem": origem_do_lead(lead, via)})
    return "ok"


def nicho_lead_badge(lead: dict) -> str:
    n = (lead.get("nicho_texto") or "").strip()
    c = (lead.get("cidade") or "").strip()
    return (f' <span class="badge badge-ativo">{esc(n)}</span>' if n else "") + \
           (f' <span class="badge badge-freemium">{esc(c)}</span>' if c else "")


def lead_detalhes_html(lead: dict) -> str:
    """Linha discreta com horario de funcionamento e Instagram do lead (quando houver)."""
    partes = []
    h = (lead.get("horario") or "").strip()
    ig = (lead.get("instagram") or "").strip()
    if h:
        partes.append(f"Horário: {esc(h)}")
    if ig.startswith("http"):
        partes.append(f'<a href="{esc(ig)}" target="_blank" rel="noopener">Instagram</a>')
    if not partes:
        return ""
    return f'<div style="font-size:12px;color:#888;margin-top:4px">{" · ".join(partes)}</div>'


def montar_oi_texto(lead: dict) -> str:
    """Troca {nome} pelo nome do lead (ou tira o marcador se nao houver nome)."""
    texto = obter_oi_texto(nicho_do_lead(lead))
    nome = (lead.get("nome") or "").strip()
    texto = texto.replace("{nome}", nome)
    texto = re.sub(r"[ \t]{2,}", " ", texto)
    texto = re.sub(r"\s+([!,.?])", r"\1", texto)
    return _saudar(texto.strip())


def obter_lead_info(tel: str) -> dict:
    try:
        return json.loads(r.get(f"{LEAD_INFO_PREFIX}{tel}") or "{}")
    except Exception:
        return {}


def resolver_nicho_texto(telefone: str, texto: str) -> str | None:
    """Converte o nicho digitado na importacao (ex: 'dentista') no arquivo de nicho."""
    nichos = listar_nichos_disponiveis()
    if not nichos or not (texto or "").strip():
        return None
    alvo = re.sub(r"[^a-z0-9]+", " ", _sem_acento(texto)).strip()
    for nome in nichos:
        base = nome[len(NICHO_ARQUIVO_PREFIX):]
        base_txt = re.sub(r"[^a-z0-9]+", " ", _sem_acento(base)).strip()
        if alvo == base_txt:
            return nome
    achados = [n for n in nichos
               if alvo and alvo in re.sub(r"[^a-z0-9]+", " ", _sem_acento(n[len(NICHO_ARQUIVO_PREFIX):]))]
    if len(achados) == 1:
        return achados[0]
    try:
        return classificar_nicho(telefone, texto)
    except Exception as e:
        print(f"ERRO ao classificar nicho do lead: {e}")
        return None


def fmt_duracao(seg) -> str:
    seg = int(seg)
    if seg < 60:
        return f"{seg} segundos"
    minutos = seg // 60
    if minutos < 60:
        return f"{minutos} minuto" + ("s" if minutos != 1 else "")
    horas, resto = divmod(minutos, 60)
    return f"{horas}h" + (f"{resto:02d}min" if resto else "")


def processar_retorno_lead(telefone: str):
    """Chamada quando chega mensagem: se o numero era um lead, ele vira usuario.
    Guarda TODOS os dados da importacao (endereco, horario, Instagram, site, nota, link do Maps...)
    em lead_info, para o agente poder usar na conversa, e mede a demora da resposta ao 'oi'."""
    lead = obter_lead(telefone)
    if not lead:
        return
    info = dict(lead)
    info.update(obter_lead_info(telefone))   # nao perde o que ja estava guardado (ex: sem_script)
    info["status"] = "respondeu"
    info["respondeu_em"] = datetime.now().isoformat()
    r.set(f"{LEAD_INFO_PREFIX}{telefone}", json.dumps(info))
    apagar_lead(telefone)   # so apaga depois de copiar tudo
    mudar_status(telefone, "respondeu")
    pend = {"nome": lead.get("nome", ""), "nicho_texto": lead.get("nicho_texto", ""), "cidade": lead.get("cidade", "")}
    if lead.get("status") == "enviado" and lead.get("enviado_em"):
        try:
            seg = int((datetime.now() - datetime.fromisoformat(lead["enviado_em"])).total_seconds())
            pend["demora_seg"] = seg
            r.set(f"{DEMORA_PREFIX}{telefone}", str(seg))
        except Exception:
            pass
    r.set(f"{CONTATO_PEND_PREFIX}{telefone}", json.dumps(pend))


SEP_MSG          = "\n\n<<<MSG>>>\n\n"   # separa mensagens que saem separadas no WhatsApp
PITCH_ENVIADO    = "pitch_enviado:"
PITCH_PADRAO = (                       # Parte 2 do Francisco, "6. Conversao"
    "É isso que seu paciente deve receber, mesmo às 23h de um domingo.\n\n"
    "E você não precisa ser refém do WhatsApp para isso acontecer.\n\n"
    "A Gente Assume para você 😉\n\n"
    "1. Quero que vocês assumam\n"
    "2. Tenho uma dúvida"
)
PERGUNTA_CONTINUAR = ("Quer continuar? É só mandar outra pergunta como se fosse um paciente.\n\n"
                      "Se preferir, paro por aqui e te conto como funciona.")
RE_CONVERSAO = re.compile(r"\[\s*CONVERS[AÃ]O\s*\]", re.I)


def obter_pitch() -> str:
    return PITCH_PADRAO   # texto da Parte 2; muda no codigo


def consumo_texto(telefone: str) -> str:
    tk = obter_tokens(telefone)
    if tk["total"] > 0:
        return f"{fmt_brl(tk['custo_brl'])} ({fmt_tokens(tk['total'])} tokens)"
    return "menos de 1 centavo"


def pitch_final_se_acabou(telefone: str, resposta_bot: str) -> str:
    """Se a resposta do bot encerra a simulacao ('fim da simulacao'), devolve a mensagem de venda
    escrita pelo sistema (com o custo real). Vazio se nao acabou, se ja foi enviada ou se o bot ja fez o pitch."""
    norm = _sem_acento(resposta_bot)
    if "fim da simulacao" not in norm and not RE_CONVERSAO.search(resposta_bot or ""):
        return ""
    if "sem mensalidade" in norm or "mensalidade de r$" in norm or r.get(f"{PITCH_ENVIADO}{telefone}"):
        return ""
    r.set(f"{PITCH_ENVIADO}{telefone}", "1")
    return obter_pitch().replace("{CONSUMO}", consumo_texto(telefone))


def frase_demora(telefone: str) -> str:
    """Frase fixa sobre a demora, escrita pelo sistema (nao depende do modelo lembrar).
    Vazia se nao houve Oi ou se a pessoa respondeu dentro do limite."""
    dados = r.get(f"{CONTATO_PEND_PREFIX}{telefone}")
    if not dados:
        return ""
    try:
        seg = json.loads(dados).get("demora_seg")
        if seg is None or int(seg) <= DEMORA_LIMITE_MIN * 60:
            return ""
        tempo = fmt_duracao(seg)
    except Exception:
        return ""
    return (f"Repara só: você levou {tempo} pra me responder. "
            "Se fosse um cliente seu esperando esse tempo no WhatsApp, ele já poderia ter procurado outro profissional 😅")


# ============================================================
# FLUXO DE PROSPECCAO: isca -> ramo lento/rapido -> demo -> conversao
# O SISTEMA escreve as mensagens fixas (nao depende da IA). A IA so conversa na demo.
# ============================================================
FLOW_PREFIX      = "flow:"
FLOW_TTL         = 60 * 60 * 24 * 30
FLUXO_LIMITE_SEG = int(float(os.environ.get("FLUXO_LIMITE_MIN", "10")) * 60)   # lento x rapido
DEMO_TROCAS      = int(os.environ.get("DEMO_TROCAS", "3"))                      # respostas da IA ate o "Quer continuar?"
TOQUE_HORAS      = float(os.environ.get("TOQUE_HORAS", "24"))                   # sem resposta -> toque
# Textos da Parte 2 do Francisco (dentistas, 11/12/2026)
PERGUNTAS_EXTRAS = ["Dói fazer o clareamento?", "Vocês aceitam cartão parcelado?", "Precisa fazer limpeza antes?"]

RESPOSTA_ISCA = ("Oi, boa tarde! Fazemos sim, o clareamento dental é um dos nossos procedimentos mais procurados.\n\n"
                 "Pra eu te orientar direitinho, você já fez algum clareamento antes ou seria a primeira vez?")
FECHO_DEMO = ("Na hora, sem ninguém parar o que está fazendo.\n\n"
              "E isso sem eu saber nada do seu negócio ainda. Com os seus preços e horários, eu resolvo tudo ali mesmo.\n\n"
              "Agora me pergunta qualquer coisa como se fosse um paciente. Vamos ver como eu me saio.\n\n"
              "Vou responder como a Clínica AGA, com dados de exemplo.")


def _saudar(txt: str) -> str:
    """'boa tarde' dos textos fixos vira a saudacao da hora (bom dia ate 12h, boa tarde ate 18h, boa noite)."""
    h = agora_brasilia().hour
    certa = "bom dia" if h < 12 else ("boa tarde" if h < 18 else "boa noite")
    return txt.replace("Oi, boa tarde!", f"Oi, {certa}!")


def obter_flow(telefone: str):
    """Devolve (chave, estado) do fluxo do numero (considera a variante com/sem o 9)."""
    for v in variantes_telefone(telefone):
        dados = r.get(f"{FLOW_PREFIX}{v}")
        if dados:
            try:
                return f"{FLOW_PREFIX}{v}", json.loads(dados)
            except Exception:
                pass
    return None, None


def salvar_flow(chave: str, fl: dict):
    r.set(chave, json.dumps(fl), ex=FLOW_TTL)


def horario_comercial() -> bool:
    from agenda import feriado
    ag = agora_brasilia()
    return ag.weekday() < 5 and 8 <= ag.hour < 19 and not feriado(ag.date())


def lead_aberto(tel: str) -> bool:
    """Horario comercial e, quando o Google Maps informou, dentro do horario de funcionamento do lead."""
    dados = obter_lead(tel) or obter_lead_info(tel)
    return horario_comercial() and EI.aberto(dados.get("horario", ""), agora_brasilia())


def _hora_curta(dt) -> str:
    return f"{dt.hour}h" + (f"{dt.minute:02d}" if dt.minute else "")


def quando_texto(iso_br: str) -> str:
    """'Ontem as 15h40' ou 'Na sexta-feira as 15h40' (se passou fim de semana)."""
    try:
        dt = datetime.fromisoformat(iso_br)
    except Exception:
        return "Há pouco"
    hora = _hora_curta(dt)
    if (agora_brasilia().date() - dt.date()).days == 1:
        return f"Ontem às {hora}"
    dias = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]
    return f"{'No' if dt.weekday() >= 5 else 'Na'} {dias[dt.weekday()]} às {hora}"


def msgs_ramo_lento(seg, fl: dict | None = None) -> list:
    t = _tp(fl)
    return [_no_nicho(x, t) for x in [
        "Preciso te contar: essa pergunta fui eu que mandei, no lugar de um paciente.\n\n"
        f"Foram {fmt_duracao(seg)} esperando a sua resposta.",
        "E eu sei por quê: quem responde o WhatsApp está sempre no meio de outra coisa.\n\n"
        "Não dá pra largar, mas também não dá pra viver refém dele.\n\n"
        "Olha como esse paciente teria sido atendido:",
        _saudar(t["resposta_isca"]),
        FECHO_DEMO,
    ]]


def msgs_ramo_rapido(tempos: list, fl: dict | None = None) -> list:
    media = sum(tempos) / max(len(tempos), 1)
    t = _tp(fl)
    return [_no_nicho(x, t) for x in [
        "Preciso te contar: essas perguntas fui eu que mandei, no lugar de um paciente.\n\n"
        f"E você mandou muito bem: resposta em {fmt_duracao(media)}, tudo certinho. Ou seja, o difícil você já tem.",
        "Mas isso tem um preço: você responde rápido porque está sempre de olho no celular.\n\n"
        "Nunca dá pra largar de verdade. E à noite e no fim de semana, ou você responde, ou fica com aquilo na cabeça.\n\n"
        "Não precisa ser assim. Olha como ele poderia ter sido atendido a qualquer momento, "
        "mesmo às 23h de um domingo qualquer:",
        _saudar(t["resposta_isca"]),
        FECHO_DEMO,
    ]]


def msgs_toque(fl: dict) -> list:
    t = _tp(fl)
    return [_no_nicho(x, t) for x in [
        f"{quando_texto(fl.get('enviado_br', ''))} mandei uma pergunta aqui, no lugar de um paciente, e ela ficou sem resposta.",
        "Imagino que você estava no meio do trabalho, e é isso mesmo: não dá pra viver no celular respondendo dúvida no WhatsApp.\n\n"
        "Mas esse paciente provavelmente já procurou outra clínica neste tempo.\n\n"
        "E não precisava ser assim. Olha como ele teria sido atendido:",
        _saudar(t["resposta_isca"]),
        FECHO_DEMO,
    ]]


def _virar_usuario(telefone: str):
    """O lead respondeu: vira usuario e a IA nao deve repetir o 'primeiro contato'."""
    processar_retorno_lead(telefone)
    r.delete(f"{CONTATO_PEND_PREFIX}{telefone}")


def fluxo_resposta(telefone: str, texto: str, chegada: datetime):
    """Se o numero esta no fluxo de prospeccao e ainda numa fase escrita pelo sistema, devolve a
    lista de mensagens a enviar. Devolve None para a IA responder (demo)."""
    chave, fl = obter_flow(telefone)
    if not fl:
        return None
    fase = fl.get("fase")

    if fase == "toque24":                      # voltou depois do toque de 24h
        _virar_usuario(telefone)
        salvar_mensagem(telefone, "user", fl.get("isca_texto") or obter_oi_texto(fl.get("nicho")))
        salvar_mensagem(telefone, "assistant", "\n\n".join(msgs_toque(fl)))
        fl["fase"] = "demo"
        salvar_flow(chave, fl)
        return None

    if fase not in ("isca", "extras"):
        return None                            # demo / fim: IA

    agora = datetime.now()
    ref = fl.get("enviado_em") if fase == "isca" else fl.get("ultimo_envio")
    try:
        seg = max(0, int((chegada - datetime.fromisoformat(ref)).total_seconds()))
    except Exception:
        seg = 0
    if fase == "isca":
        _virar_usuario(telefone)
        fl["tempos"] = []
    fl.setdefault("tempos", []).append(seg)
    salvar_mensagem(telefone, "user", texto)

    tempos = fl["tempos"]
    if seg > FLUXO_LIMITE_SEG:
        msgs = msgs_ramo_lento(max(tempos), fl)
    elif len(tempos) <= len(extras := _tp(fl)["perguntas_extras"]):
        msgs = [extras[len(tempos) - 1]]
        fl["fase"] = "extras"
        fl["ultimo_envio"] = agora.isoformat()
        salvar_flow(chave, fl)
        salvar_mensagem(telefone, "assistant", msgs[0])
        return msgs
    else:
        msgs = msgs_ramo_rapido(tempos, fl)

    fl["fase"] = "demo"
    fl["trocas"] = 0
    salvar_flow(chave, fl)
    salvar_mensagem(telefone, "assistant", "\n\n".join(msgs))
    return msgs


def pitch_forcado(telefone: str) -> str:
    """Mensagem final de conversao (uma vez so por conversa)."""
    if r.get(f"{PITCH_ENVIADO}{telefone}"):
        return ""
    r.set(f"{PITCH_ENVIADO}{telefone}", "1")
    return obter_pitch().replace("{CONSUMO}", consumo_texto(telefone))


PRECO_PADRAO = 89.0


def texto_preco() -> str:
    """O que o assistente de vendas diz do preco: o valor do card Plano em /admin/clinicas (padrao R$ 89)."""
    try:
        from clinicas import valor_plano
        v = valor_plano() or PRECO_PADRAO
    except Exception:
        v = PRECO_PADRAO
    reais = f"{v:.2f}".replace(".", ",").replace(",00", "")
    return f"mensalidade de R$ {reais}, sem fidelidade"


def link_contratar(telefone: str) -> str:
    _app = (os.environ.get("APP_URL") or BASE_URL).rstrip("/")
    return f"{_app}/entrar?tel={re.sub(r'[^0-9]', '', telefone)}"


def bloco_prospeccao(telefone: str) -> str:
    _, fl = obter_flow(telefone)
    if not fl or fl.get("fase") not in ("demo", "fim"):
        return ""
    txt = ("\n\n=== MODO PROSPECCAO ===\n"
           "O SISTEMA ja enviou o aviso de que isto e uma simulacao e a primeira pergunta ao 'paciente'. "
           "NAO se apresente de novo, NAO repita o aviso e NAO use a MENSAGEM 1 do script do nicho. "
           "A pessoa e um profissional fazendo o papel de paciente: atenda-a como paciente e siga as mensagens 2, 3 e 4 do "
           "script do nicho, uma pergunta por vez, respondendo antes qualquer pergunta direta dela. "
           "Responda como a Clinica AGA, com os dados de exemplo da Parte 3, sem inventar nada fora dela. "
           "NAO escreva venda e NAO fale de custo enquanto a pessoa estiver perguntando como paciente: quem decide o ritmo e ela. "
           "Depois de algumas trocas o SISTEMA pergunta se ela quer continuar. "
           "Quando a pessoa pedir para saber como funciona (ou disser para parar a demonstracao), escreva so uma frase de troca "
           "de papel (\"Essa foi a Clinica AGA atendendo.\") e termine a mensagem com [CONVERSAO]: o SISTEMA envia a mensagem "
           "de conversao com as opcoes 1 e 2.\n")
    if fl.get("fase") == "fim":
        txt += ("A mensagem de conversao com as opcoes JA foi enviada. Se a pessoa responder 1 (ou disser que quer contratar): "
                "mande a \"Resposta à opção 1\" da Parte 2, com as palavras de la. "
                "Se responder 2 ou fizer uma pergunta: responda curto e direto, como A Gente Assume "
                f"(voce cuida do WhatsApp do negocio, responde os clientes 24h; {texto_preco()}), "
                "e termine com \"Qual a sua proxima duvida?\", sem repetir o menu.\n")
    return txt + "=== FIM ===\n"


def bloco_primeiro_contato(telefone: str) -> str:
    dados = r.get(f"{CONTATO_PEND_PREFIX}{telefone}")
    if not dados:
        return ""
    try:
        pend = json.loads(dados)
    except Exception:
        return ""
    nome = (pend.get("nome") or "").strip()
    seg = pend.get("demora_seg")
    nicho = obter_nicho(telefone)
    linhas = ["\n\n=== PRIMEIRO CONTATO (VOCE INICIOU A CONVERSA) ==="]
    if seg is not None:
        if int(seg) > DEMORA_LIMITE_MIN * 60:
            linhas.append(
                "Voce mandou um 'oi' primeiro e a pessoa demorou para responder. O SISTEMA ja escreve, antes da sua mensagem, "
                "uma frase sobre essa demora. NAO comente a demora, NAO repita essa ideia e NAO escreva nada sobre tempo de resposta: "
                "comece direto pela saudacao com o nome e siga as instrucoes abaixo.")
        else:
            linhas.append("Voce mandou um 'oi' primeiro e ela respondeu rapido. NAO comente sobre demora.")
    if nome:
        linhas.append(f"O nome da pessoa e '{nome}'. Chame-a por esse nome (do jeito que foi informado, ex: Dr. ou Dra. se constar).")
    if nicho:
        area = nicho[len(NICHO_ARQUIVO_PREFIX):].replace("_", " ") if nicho.startswith(NICHO_ARQUIVO_PREFIX) else nicho
        linhas.append(
            f"Voce JA SABE a area dela ({area}): NAO pergunte a area. Nesta primeira resposta, em uma unica mensagem: "
            "(1) a frase sobre a demora, se houver; (2) chame pelo nome, se souber; (3) apresente-se em 1 frase como A Gente Assume; "
            "(4) emende a MENSAGEM 1 do SCRIPT DO NICHO ATUAL (que avisa da simulacao e ja "
            "comeca o atendimento). Maximo 6 linhas.")
    elif (pend.get("nicho_texto") or "").strip():
        linhas.append(
            f"Voce JA SABE a area dela: {pend['nicho_texto']} (nao ha script pronto). NAO pergunte a area. "
            "Nesta primeira resposta, em uma unica mensagem: (1) a frase sobre a demora, se houver; (2) chame pelo nome, se souber; "
            "(3) apresente-se em 1 frase como A Gente Assume; (4) use a segunda mensagem da etapa 0 da Parte 2 "
            "(area sem nicho cadastrado) e convide a mandar a primeira mensagem como cliente. Maximo 6 linhas.")
    else:
        linhas.append("Em seguida, na mesma mensagem, apresente-se e pergunte qual e o negocio dela. Maximo 5 linhas.")
    linhas.append("Isso vale SO nesta primeira resposta: depois nao volte a falar da demora nem se reapresente.")
    linhas.append("=== FIM DO PRIMEIRO CONTATO ===\n")
    return "\n".join(linhas)


# ============================================================
# PROCESSAMENTO DE MIDIA
# ============================================================

async def _baixar(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=60) as http:
        return (await http.get(url)).content


async def transcrever_audio(url_audio: str = "", conteudo: bytes | None = None) -> str:
    if not GROQ_API_KEY:
        return "[Audio recebido, mas GROQ_API_KEY nao configurada]"
    try:
        if conteudo is None:
            conteudo = await _baixar(url_audio)
        async with httpx.AsyncClient(timeout=60) as http:
            response = await http.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                files={"file": ("audio.ogg", conteudo, "audio/ogg")},
                data={"model": "whisper-large-v3", "language": "pt"}
            )
            if response.status_code == 200:
                texto = response.json().get("text", "")
                return f"[Audio transcrito]: {texto}"
            return "[Nao foi possivel transcrever o audio]"
    except Exception as e:
        print(f"ERRO ao transcrever audio: {e}")
        return "[Erro ao processar audio]"


async def extrair_texto_pdf(url_arquivo: str = "", conteudo: bytes | None = None) -> str:
    try:
        import pdfplumber
        if conteudo is None:
            conteudo = await _baixar(url_arquivo)
        with pdfplumber.open(io.BytesIO(conteudo)) as pdf:
            paginas = []
            for i, pagina in enumerate(pdf.pages[:20]):
                texto = pagina.extract_text()
                if texto:
                    paginas.append(f"[Pagina {i+1}]\n{texto}")
        texto_completo = "\n\n".join(paginas)
        return f"[Conteudo do PDF enviado pelo usuario]:\n{texto_completo[:8000]}"
    except Exception as e:
        print(f"ERRO ao ler PDF: {e}")
        return "[Nao foi possivel ler o PDF]"


async def extrair_texto_excel(url_arquivo: str = "", conteudo: bytes | None = None) -> str:
    try:
        import openpyxl
        if conteudo is None:
            conteudo = await _baixar(url_arquivo)
        wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
        linhas_total = []
        for nome_aba in wb.sheetnames[:3]:
            ws = wb[nome_aba]
            linhas_total.append(f"[Aba: {nome_aba}]")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 100:
                    linhas_total.append("... (mais linhas omitidas)")
                    break
                linha = " | ".join(str(c) if c is not None else "" for c in row)
                if linha.strip():
                    linhas_total.append(linha)
        texto_completo = "\n".join(linhas_total)
        return f"[Conteudo da planilha enviada pelo usuario]:\n{texto_completo[:8000]}"
    except Exception as e:
        print(f"ERRO ao ler Excel: {e}")
        return "[Nao foi possivel ler a planilha]"


async def processar_midia(dados: dict) -> str | None:
    """Audio, PDF e planilha. Na Z-API vem um link; na Evolution vem o arquivo em base64."""
    def _conteudo(m: dict) -> bytes | None:
        return WA.b64_para_bytes(m["base64"]) if m.get("base64") else None

    audio = dados.get("audio", {})
    if audio:
        if audio.get("audioUrl") or audio.get("base64"):
            return await transcrever_audio(audio.get("audioUrl", ""), _conteudo(audio))
        return "[Audio recebido, mas nao foi possivel baixar]"
    documento = dados.get("document", {})
    if documento:
        url      = documento.get("documentUrl", "")
        filename = documento.get("fileName", "").lower()
        mime     = documento.get("mimeType", "").lower()
        conteudo = _conteudo(documento)
        if not url and conteudo is None:
            return None
        if "pdf" in mime or filename.endswith(".pdf"):
            return await extrair_texto_pdf(url, conteudo)
        if any(x in mime for x in ["excel", "spreadsheet", "xlsx", "xls"]) or \
           filename.endswith((".xlsx", ".xls")):
            return await extrair_texto_excel(url, conteudo)
        return f"[Arquivo recebido: {filename} — tipo nao suportado para leitura automatica]"
    return None

# ============================================================
# CSS DO PAINEL
# ============================================================
CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: Arial, sans-serif; background: #f0f2f5; color: #333; }
header { background: #1a1a2e; color: white; padding: 16px 24px; display: flex; align-items: center; gap: 12px; }
header h1 { font-size: 18px; }
header a { color: #aab4ff; text-decoration: none; font-size: 14px; margin-left: auto; }
header a:hover { text-decoration: underline; }
.container { max-width: 860px; margin: 30px auto; padding: 0 20px; }
.card { background: white; border-radius: 12px; padding: 20px; margin-bottom: 16px; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
.card h2 { font-size: 16px; margin-bottom: 16px; color: #555; }
a { color: #4f46e5; text-decoration: none; }
a:hover { text-decoration: underline; }
.badge { display: inline-block; border-radius: 20px; padding: 2px 10px; font-size: 12px; margin-left: 8px; }
.badge-premium { background: #fef9c3; color: #b45309; }
.badge-freemium { background: #f1f5f9; color: #64748b; }
.badge-ativo { background: #dcfce7; color: #16a34a; }
.badge-inativo { background: #fee2e2; color: #dc2626; }
.badge-pendente { background: #fef3c7; color: #d97706; }
.aluno-row { display: flex; justify-content: space-between; align-items: center; padding: 12px 0; border-bottom: 1px solid #f0f0f0; }
.aluno-row:last-child { border-bottom: none; }
.aluno-info { font-size: 12px; color: #999; margin-top: 4px; max-width: 540px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.btn { display: inline-block; padding: 6px 14px; border-radius: 8px; font-size: 13px; cursor: pointer; border: none; text-decoration: none; }
.btn-primary { background: #4f46e5; color: white; }
.btn-primary:hover { background: #4338ca; text-decoration: none; color: white; }
.btn-success { background: #dcfce7; color: #16a34a; }
.btn-success:hover { background: #bbf7d0; text-decoration: none; }
.btn-danger { background: #fee2e2; color: #dc2626; }
.btn-danger:hover { background: #fecaca; text-decoration: none; }
.btn-warning { background: #fef3c7; color: #d97706; }
.btn-warning:hover { background: #fde68a; text-decoration: none; }
.back { display: inline-block; margin-bottom: 16px; font-size: 14px; }
.total { font-size: 13px; color: #888; margin-bottom: 16px; }
.chat { display: flex; flex-direction: column; gap: 10px; }
.msg { display: flex; flex-direction: column; max-width: 80%; }
.msg.usuario { align-self: flex-end; align-items: flex-end; }
.msg.agente { align-self: flex-start; align-items: flex-start; }
.label { font-size: 11px; color: #aaa; margin-bottom: 3px; padding: 0 6px; }
.balao { padding: 10px 14px; border-radius: 16px; font-size: 14px; line-height: 1.6; }
.usuario .balao { background: #dcf8c6; border-bottom-right-radius: 4px; }
.agente .balao { background: #f8f8f8; border-bottom-left-radius: 4px; box-shadow: 0 1px 2px rgba(0,0,0,0.08); }
textarea { width: 100%; padding: 12px; border: 1px solid #ddd; border-radius: 8px; font-size: 14px; font-family: monospace; line-height: 1.6; resize: vertical; min-height: 300px; }
textarea:focus { outline: none; border-color: #4f46e5; box-shadow: 0 0 0 2px rgba(79,70,229,0.1); }
input[type=text], input[type=number] { width: 100%; padding: 10px; border: 1px solid #ddd; border-radius: 8px; font-size: 14px; }
.success { background: #dcfce7; color: #16a34a; padding: 10px 16px; border-radius: 8px; margin-bottom: 16px; font-size: 14px; }
.nav { display: flex; gap: 12px; margin-bottom: 20px; flex-wrap: wrap; }
.nav a { padding: 8px 16px; border-radius: 8px; background: white; font-size: 14px; box-shadow: 0 1px 3px rgba(0,0,0,0.08); }
.nav a.ativo { background: #4f46e5; color: white; }
.nav a:hover { text-decoration: none; background: #e0e7ff; }
.nav a.ativo:hover { background: #4338ca; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 20px; }
.stat { background: white; border-radius: 12px; padding: 16px; text-align: center; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
.stat .num { font-size: 28px; font-weight: bold; color: #4f46e5; }
.stat .label { font-size: 12px; color: #888; margin-top: 4px; }
"""

def base_html(titulo: str, conteudo: str, pagina_ativa: str = "") -> str:
    nav = {
        "usuarios":    ("Usuarios",    "/admin"),
        "leads":       ("Leads",       "/admin/leads"),
        "clinicas":    ("Clínicas",    "/admin/clinicas"),
        "nichos":      ("Nichos",      "/admin/nichos"),
        "assinaturas": ("Assinaturas", "/admin/assinaturas"),
        "agenda":      ("Agenda",      "/admin/agenda"),
        "consultas":   ("Consultas",   "/admin/consultas"),
        "prompt":      ("Prompt antigo", "/admin/prompt"),
        "arquivos":    ("Arquivos",    "/admin/arquivos"),
        "whatsapp":    ("WhatsApp",    "/admin/whatsapp"),
    }
    nav_html = ""
    for chave, (label, url) in nav.items():
        ativo = 'class="ativo"' if pagina_ativa == chave else ""
        nav_html += f'<a href="{url}" {ativo}>{label}</a>'

    return f"""<!DOCTYPE html>
<html lang="pt-br">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{titulo} — {AGENT_NAME}</title>
    <style>{CSS}</style>
</head>
<body>
    <header>
        <span>🧠</span>
        <h1>{AGENT_NAME} — Painel Admin</h1>
        <a href="/admin">Inicio</a>
    </header>
    <div class="container">
        <div class="nav">{nav_html}</div>
        {conteudo}
    </div>
</body>
</html>"""

# ============================================================
# FUNCOES AUXILIARES
# ============================================================

async def enviar_whatsapp(telefone: str, mensagem: str):
    """Envia pelo provedor ativo (WHATSAPP_PROVEDOR: zapi ou evolution)."""
    return await WA.enviar_texto(telefone, mensagem)


# Se alguem apagar a Parte 1 no admin, o numero de vendas nao fica sem instrucao nenhuma.
SEM_PARTE1 = ("Você fala como A Gente Assume, que cuida do WhatsApp de pequenos negócios. Escreva em português do Brasil, com "
              "mensagens curtas, uma pergunta por vez e sem emoji. Nunca invente informação: se não souber, diga que vai confirmar.")


def _textos_do_nicho(nicho) -> tuple[dict, bool]:
    """(cadastro cujos textos valem para esta pessoa, se é mesmo o nicho dela). Sem nicho cadastrado, vale a
    Clínica AGA, como manda a etapa 0 da Parte 2."""
    import nichos as NI
    cad = NI.nicho_do_arquivo(nicho)
    if cad and any((cad.get(k) or "").strip() for k in ("parte3", "parte3_demo")):
        return cad, True
    return NI.obter_nicho(NI.NICHO_PADRAO), False


def bloco_vendas(telefone: str, nicho) -> str:
    """O que so o sistema sabe do numero de vendas: quem escreve aqui, o que ja se sabe da pessoa e o que ja foi enviado.
    O que falar esta nas Partes 1, 2 e 3 (textos do Francisco); aqui so se diz qual trecho vale agora."""
    cad, proprio = _textos_do_nicho(nicho)
    ficticio = cad.get("ficticio") or "Clínica AGA"
    linhas = [
        "\n\n=== NESTE NÚMERO (instruções do sistema) ===",
        "Este é o WhatsApp da própria A Gente Assume. Quem escreve é dono ou equipe de um negócio que está conhecendo a gente. "
        "Seu papel aqui é \"A Gente Assume\" (Parte 1); você só vira o negócio fictício durante a demonstração.",
        "Da Parte 2, o SISTEMA envia a isca, os ramos, a mensagem de conversão com as opções 1 e 2 e a nutrição: não mande nada disso. "
        "Você usa a etapa 0, a demonstração e a resposta à opção 1.",
        f"DEMONSTRAÇÃO: siga o \"Modo demonstração\" da Parte 3. Você é a {ficticio}, com a ficha de exemplo, até a pessoa pedir para "
        "parar. Durante a demonstração, pergunta de preço é sobre a consulta ou o serviço do exemplo, não sobre a mensalidade, e "
        "{valor da ficha} é o preço da ficha de exemplo. Nunca mande chaves { }.",
    ]
    area = (obter_lead_info(telefone).get("nicho_texto") or "").strip()
    if not nicho and not proprio:
        linhas.append((f"A área desta pessoa é {area}, que não tem nicho cadastrado. Não pergunte a área: quando ela quiser ver, use a "
                       "segunda mensagem da etapa 0 da Parte 2 e demonstre.") if area else
                      ("Você ainda não sabe qual é o negócio desta pessoa. Se ela só cumprimentou, cumprimente. Se quer ver como "
                       "funciona, use a etapa 0 da Parte 2, com as palavras de lá. Se perguntou outra coisa, responda e termine "
                       "perguntando qual é o negócio dela. Se ela já disse a área e você está lendo este aviso, a área não tem nicho "
                       "cadastrado: vale a segunda mensagem da etapa 0. Não comece a demonstração antes de saber a área."))
    linhas += [
        "Não pergunte o nome do negócio, o nome da pessoa nem as dificuldades dela, e não comece a ativação (as 7 confirmações) "
        "por aqui: isso acontece depois que ela entra pelo link.",
        "CONTRATAR: quando a pessoa disser que quer contratar, ou responder 1 depois das opções, mande na mesma hora a \"Resposta à "
        "opção 1\" da Parte 2, com as palavras de lá, sem oferecer demonstração antes e sem perguntar nada. "
        f"O link é {link_contratar(telefone)} . Não existe reunião, ligação nem visita para contratar.",
        f"Preço de hoje, para quando perguntarem: {texto_preco()}. Se outro texto disser outro valor, vale este.",
    ]
    if r.get(f"{PITCH_ENVIADO}{telefone}"):
        linhas.append("A mensagem de conversão com as opções 1 e 2 já foi enviada: não repita.")
    else:
        linhas.append("FIM DA DEMONSTRAÇÃO: quando a pessoa pedir para parar ou para saber como funciona, escreva só "
                      f"\"Essa foi a {ficticio} atendendo.\" e termine com [CONVERSAO], sem explicar o serviço nessa "
                      "mensagem: o SISTEMA manda logo depois a mensagem de conversão com as opções 1 e 2.")
    return "\n".join(linhas) + "\n=== FIM ===\n"


def montar_prompt_vendas(telefone: str, nicho) -> str:
    """Prompt do numero de vendas: Parte 1 + Parte 2 e Parte 3 (Manual e Demonstracao) do nicho + instrucoes do sistema.
    O prompt principal antigo (/admin/prompt) nao entra mais."""
    import nichos as NI
    partes = []
    parte1 = NI.obter_parte1().strip()
    if parte1:
        partes.append("=== PARTE 1: TOM E DIRETRIZ GERAL ===\n"
                      + NI.preencher(injetar_arquivos_no_prompt(parte1), "A Gente Assume") + "\n=== FIM DA PARTE 1 ===\n")
    else:
        print("VENDAS: Parte 1 vazia em /admin/nichos")
        partes.append(SEM_PARTE1)
    cad, _ = _textos_do_nicho(nicho)
    ficticio = cad.get("ficticio") or "Clínica AGA"
    roteiro = (obter_arquivo(nicho) if nicho else "") or cad.get("parte2") or ""
    if roteiro.strip():
        partes.append("\n\n=== PARTE 2: FLUXO DE PROSPECÇÃO ===\n"
                      + roteiro.replace("[link]", link_contratar(telefone)) + "\n=== FIM DA PARTE 2 ===\n")
    for campo, titulo in (("parte3", "MANUAL DO ATENDIMENTO"), ("parte3_demo", f"DEMONSTRAÇÃO, como {ficticio}")):
        if (cad.get(campo) or "").strip():
            partes.append(f"\n\n=== PARTE 3: {titulo} ===\n{NI.preencher(cad[campo], ficticio)}\n=== FIM ===\n")
    return "".join(partes) + bloco_vendas(telefone, nicho) + bloco_primeiro_contato(telefone) + bloco_prospeccao(telefone)


async def chamar_claude(telefone: str, mensagem_usuario: str) -> str:
    processar_retorno_lead(telefone)

    salvar_mensagem(telefone, "user", mensagem_usuario)
    historico = obter_historico(telefone)

    _agora_br  = agora_brasilia()
    hoje       = _agora_br.strftime("%d/%m/%Y") + " " + _agora_br.strftime("%H:%M") + " (horario de Brasilia)"
    dia_semana = ["segunda-feira","terca-feira","quarta-feira","quinta-feira",
                  "sexta-feira","sabado","domingo"][_agora_br.weekday()]

    # Nicho: descobre uma vez, guarda, e carrega SOMENTE o arquivo desse nicho
    nicho = obter_nicho(telefone)
    _info = obter_lead_info(telefone)
    if not nicho:
        if _info.get("nicho_texto") and not _info.get("sem_script"):
            nicho = resolver_nicho_texto(telefone, _info["nicho_texto"])
            if not nicho:
                _info["sem_script"] = True
                r.set(f"{LEAD_INFO_PREFIX}{telefone}", json.dumps(_info))
        if not nicho and not _info.get("sem_script"):
            try:
                nicho = _nicho_pelas_palavras(mensagem_usuario) or classificar_nicho(telefone, mensagem_usuario)
            except Exception as e:
                print(f"ERRO ao classificar nicho: {e}")
                nicho = None
        if nicho:
            salvar_nicho(telefone, nicho)
            print(f"NICHO de {telefone}: {nicho}")

    system = montar_prompt_vendas(telefone, nicho) + f"\n\nDATA ATUAL: {dia_semana}, {hoje}"
    prefixo_demora = frase_demora(telefone)

    resposta = client.messages.create(
        model=AGENT_MODEL,
        max_tokens=1024,
        system=system,
        messages=historico
    )
    registrar_tokens(telefone, resposta.usage)
    r.delete(f"{CONTATO_PEND_PREFIX}{telefone}")

    texto_bot = re.sub(r"\*\*(\S(?:.*?\S)?)\*\*", r"*\1*", resposta.content[0].text)     # negrito do WhatsApp
    from clinicas import sem_emoji
    texto_bot = sem_emoji(texto_bot)       # Parte 1: sem emoji. O 😉 da conversao entra depois, pelo sistema
    partes = ([prefixo_demora] if prefixo_demora else []) + [texto_bot]
    pitch = pitch_final_se_acabou(telefone, texto_bot)
    _chave_fl, _fl = obter_flow(telefone)
    partes[-1] = RE_CONVERSAO.sub("", partes[-1]).strip()
    continuar = ""
    if _fl and _fl.get("fase") == "demo":
        _fl["trocas"] = int(_fl.get("trocas", 0)) + 1
        # Parte 2: depois de 3 ou 4 trocas, pergunta se quer continuar; a conversao so quando a pessoa pedir
        if not pitch and _fl["trocas"] >= DEMO_TROCAS and not _fl.get("continuar_enviado"):
            continuar = PERGUNTA_CONTINUAR
            _fl["continuar_enviado"] = True
        if pitch:
            _fl["fase"] = "fim"
        salvar_flow(_chave_fl, _fl)
    if pitch:
        partes.append(pitch)
    elif continuar:
        partes.append(continuar)
    texto_resposta = "\n\n".join(partes)          # o que fica no historico
    salvar_mensagem(telefone, "assistant", texto_resposta)

    return SEP_MSG.join(partes)                    # o que sai no WhatsApp (mensagens separadas)

# ============================================================
# ROTAS PUBLICAS
# ============================================================

@app.get("/")
def status():
    return {"status": f"{AGENT_NAME} online"}


# ============================================================
# PAINEL ADMIN — AGENDA
# ============================================================

@app.get("/admin/agenda", response_class=HTMLResponse)
def painel_agenda(admin: str = Depends(verificar_admin), msg: str = ""):
    agendamentos = listar_agendamentos(apenas_futuros=False)
    config       = obter_config_agenda()
    aviso = f'<div class="success">{msg}</div>' if msg else ""

    futuros    = [a for a in agendamentos if a.get("status") == "confirmado" and a.get("data","") >= datetime.now().strftime("%Y-%m-%d")]
    pendentes  = [a for a in agendamentos if a.get("status") == "pendente"]
    passados   = [a for a in agendamentos if a.get("status") == "confirmado" and a.get("data","") < datetime.now().strftime("%Y-%m-%d")]
    cancelados = [a for a in agendamentos if a.get("status") == "cancelado"]

    def render_ag(lista, mostrar_acoes=True):
        if not lista:
            return "<p style='color:#888;padding:12px 0'>Nenhum.</p>"
        rows = ""
        for ag in lista:
            tel  = ag.get("telefone","—")
            nome = ag.get("nome","—")
            data = ag.get("data","")
            hora = ag.get("hora","—")
            ag_id = criar_agendamento_id(data, hora)
            try:
                data_br = datetime.strptime(data, "%Y-%m-%d").strftime("%d/%m/%Y")
            except Exception:
                data_br = data
            status = ag.get("status","—")
            badge_cor = {"confirmado":"badge-ativo","pendente":"badge-pendente","cancelado":"badge-inativo"}.get(status,"")
            acoes = ""
            if mostrar_acoes:
                acoes = f'<a href="/admin/agenda/cancelar/{ag_id}" onclick="return confirm(\'Cancelar este agendamento?\')" class="btn btn-warning" style="margin-right:6px">Cancelar</a>'
                acoes += f'<a href="/admin/agenda/apagar/{ag_id}" onclick="return confirm(\'Apagar permanentemente?\')" class="btn btn-danger">Apagar</a>'
            rows += f"""
            <div class="aluno-row">
                <div>
                    <div><strong>{nome}</strong> <span class="badge {badge_cor}">{status}</span></div>
                    <div class="aluno-info">📅 {data_br} as {hora} | 📱 {tel}</div>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap">{acoes}</div>
            </div>"""
        return rows

    # Bloqueios ativos
    bloqueios_chaves = r.keys(f"{BLOQUEIO_PREFIX}*")
    bloqueios_html = ""
    for chave in sorted(bloqueios_chaves):
        bl = chave.replace(BLOQUEIO_PREFIX, "")
        bloqueios_html += f"""
        <div class="aluno-row">
            <div><div>{bl.replace('_dia',' — DIA INTEIRO').replace('_',' as ')}</div></div>
            <a href="/admin/agenda/desbloquear/{bl}" class="btn btn-success">Desbloquear</a>
        </div>"""
    if not bloqueios_html:
        bloqueios_html = "<p style='color:#888;padding:12px 0'>Nenhum bloqueio ativo.</p>"

    horarios_check = ""
    for h in ["08:00","09:00","10:00","11:00","12:00","13:00","14:00","15:00","16:00","17:00","18:00","19:00","20:00"]:
        checked = "checked" if h in config.get("horarios", HORARIOS_PADRAO) else ""
        horarios_check += f'<label style="margin-right:12px;font-size:14px"><input type="checkbox" name="horarios" value="{h}" {checked}> {h}</label>'

    conteudo = f"""
    {aviso}
    <div class="stats">
        <div class="stat"><div class="num">{len(futuros)}</div><div class="label">Proximas</div></div>
        <div class="stat"><div class="num">{len(pendentes)}</div><div class="label">Pendentes</div></div>
        <div class="stat"><div class="num">{len(passados)}</div><div class="label">Realizadas</div></div>
    </div>

    <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
            <h2>Proximas consultas ({len(futuros)})</h2>
            <a href="/admin/agenda/nova" class="btn btn-primary">+ Novo agendamento</a>
        </div>
        {render_ag(futuros)}
    </div>

    <div class="card">
        <h2>Pendentes de pagamento ({len(pendentes)})</h2>
        {render_ag(pendentes)}
    </div>

    <div class="card">
        <h2>Bloquear data ou horario</h2>
        <form method="post" action="/admin/agenda/bloquear" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
            <div>
                <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">Data</label>
                <input type="date" name="data" required style="padding:10px;border:1px solid #ddd;border-radius:8px;font-size:14px">
            </div>
            <div>
                <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">Horario (vazio = dia inteiro)</label>
                <input type="text" name="hora" placeholder="ex: 14:00" style="width:130px;padding:10px;border:1px solid #ddd;border-radius:8px;font-size:14px">
            </div>
            <button type="submit" class="btn btn-warning">Bloquear</button>
        </form>
        <div style="margin-top:16px">{bloqueios_html}</div>
    </div>

    <div class="card">
        <h2>Configurar horarios disponiveis</h2>
        <form method="post" action="/admin/agenda/config">
            <div style="margin-bottom:16px;line-height:2.2">{horarios_check}</div>
            <div style="margin-bottom:12px">
                <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">Valor da consulta (R$)</label>
                <input type="number" name="valor" value="{config.get('valor', VALOR_CONSULTA)}" step="0.01" style="width:160px;padding:10px;border:1px solid #ddd;border-radius:8px;font-size:14px">
            </div>
            <button type="submit" class="btn btn-primary">Salvar configuracoes</button>
        </form>
    </div>

    <div class="card">
        <h2>Consultas realizadas ({len(passados)})</h2>
        {render_ag(passados, False)}
    </div>
    <div class="card">
        <h2>Canceladas ({len(cancelados)})</h2>
        {render_ag(cancelados, False)}
    </div>"""

    return HTMLResponse(base_html("Agenda", conteudo, "agenda"))


@app.get("/admin/agenda/nova", response_class=HTMLResponse)
def novo_agendamento_get(admin: str = Depends(verificar_admin)):
    conteudo = """
    <a class="back" href="/admin/agenda">← Voltar</a>
    <div class="card">
        <h2>Novo agendamento manual</h2>
        <form method="post" action="/admin/agenda/nova">
            <div style="margin-bottom:12px">
                <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">Nome do paciente</label>
                <input type="text" name="nome" required placeholder="Maria Silva">
            </div>
            <div style="margin-bottom:12px">
                <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">WhatsApp (com DDD)</label>
                <input type="text" name="telefone" required placeholder="5511999998888">
            </div>
            <div style="margin-bottom:12px;display:flex;gap:12px">
                <div style="flex:1">
                    <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">Data</label>
                    <input type="date" name="data" required style="width:100%;padding:10px;border:1px solid #ddd;border-radius:8px;font-size:14px">
                </div>
                <div style="flex:1">
                    <label style="font-size:13px;color:#555;display:block;margin-bottom:4px">Horario</label>
                    <input type="text" name="hora" required placeholder="14:00" style="width:100%;padding:10px;border:1px solid #ddd;border-radius:8px;font-size:14px">
                </div>
            </div>
            <button type="submit" class="btn btn-primary">Criar agendamento</button>
        </form>
    </div>"""
    return HTMLResponse(base_html("Novo Agendamento", conteudo, "agenda"))


@app.post("/admin/agenda/nova")
async def novo_agendamento_post(
    nome: str = Form(...),
    telefone: str = Form(...),
    data: str = Form(...),
    hora: str = Form(...),
    admin: str = Depends(verificar_admin)
):
    ag_id = criar_agendamento_id(data, hora)
    ag = {
        "id": ag_id, "data": data, "hora": hora,
        "telefone": telefone, "nome": nome,
        "status": "confirmado",
        "origem": "manual",
        "criado_em": datetime.now().isoformat()
    }
    salvar_agendamento(ag)
    return RedirectResponse(url="/admin/agenda?msg=Agendamento+criado!", status_code=303)


@app.get("/admin/agenda/cancelar/{ag_id:path}")
async def cancelar_ag(ag_id: str, admin: str = Depends(verificar_admin)):
    ag = obter_agendamento(ag_id)
    if ag:
        cancelar_agendamento(ag_id)
        tel = ag.get("telefone","")
        if tel:
            data_br = datetime.strptime(ag.get("data",""), "%Y-%m-%d").strftime("%d/%m/%Y") if ag.get("data") else ""
            await enviar_whatsapp(tel,
                f"Sua consulta do dia {data_br} as {ag.get('hora','')} foi cancelada.\n\nSe quiser marcar outro dia, é só chamar aqui.")
    return RedirectResponse(url="/admin/agenda?msg=Agendamento+cancelado!")


@app.get("/admin/agenda/apagar/{ag_id:path}")
def apagar_ag(ag_id: str, admin: str = Depends(verificar_admin)):
    apagar_agendamento(ag_id)
    return RedirectResponse(url="/admin/agenda?msg=Agendamento+apagado!")


@app.post("/admin/agenda/bloquear")
async def bloquear_rota(
    data: str = Form(...),
    hora: str = Form(""),
    admin: str = Depends(verificar_admin)
):
    if hora.strip():
        bloquear_horario(data, hora.strip())
        msg = f"Horario+{hora}+em+{data}+bloqueado!"
    else:
        bloquear_dia(data)
        msg = f"Dia+{data}+bloqueado!"
    return RedirectResponse(url=f"/admin/agenda?msg={msg}", status_code=303)


@app.get("/admin/agenda/desbloquear/{chave:path}")
def desbloquear_rota(chave: str, admin: str = Depends(verificar_admin)):
    r.delete(f"{BLOQUEIO_PREFIX}{chave}")
    return RedirectResponse(url="/admin/agenda?msg=Desbloqueado!")


@app.post("/admin/agenda/config")
async def salvar_config_agenda_rota(
    request: Request,
    valor: float = Form(VALOR_CONSULTA),
    admin: str = Depends(verificar_admin)
):
    form = await request.form()
    horarios = form.getlist("horarios")
    config = obter_config_agenda()
    config["horarios"] = sorted(horarios)
    config["valor"]    = valor
    salvar_config_agenda(config)
    return RedirectResponse(url="/admin/agenda?msg=Configuracoes+salvas!", status_code=303)

# ============================================================
# WEBHOOK MERCADO PAGO
# ============================================================

@app.post("/webhook/mercadopago")
async def webhook_mercadopago(request: Request):
    """Recebe notificacoes de pagamento do Mercado Pago."""
    try:
        dados = await request.json()
        print(f"MP WEBHOOK: {json.dumps(dados)[:300]}")

        tipo  = dados.get("type") or dados.get("action", "")
        id_mp = dados.get("data", {}).get("id") or dados.get("id")

        if not id_mp:
            return {"status": "ignorado"}

        # Assinatura de clinica (area da clinica, clinicas.py)? Se for, para aqui.
        from clinicas import tratar_webhook_mp
        if await tratar_webhook_mp(str(tipo), str(id_mp)):
            return {"status": "ok"}

        print(f"MP WEBHOOK sem clinica correspondente: {tipo} {id_mp}")
        return {"status": "ignorado"}
    except Exception as e:
        print(f"ERRO webhook MP: {e}")
        return {"status": "erro", "detalhe": str(e)}


# ============================================================
# PAINEL ADMIN — USUARIOS
# ============================================================

@app.get("/admin", response_class=HTMLResponse)
def painel_admin(admin: str = Depends(verificar_admin)):
    chaves = r.keys("historico:*")

    total_usuarios  = len(chaves)
    total_premium   = len([1 for c in r.keys(f"{ASSINATURA_PREFIX}*")
                           if json.loads(r.get(c) or "{}").get("status") == "ativo"])
    total_consultas = len([1 for c in r.keys(f"{CONSULTA_PREFIX}*")
                           if not json.loads(r.get(c) or "{}").get("atendido")])

    tk_geral = obter_tokens("total")

    stats = f"""
    <div class="stats">
        <div class="stat"><div class="num">{total_usuarios}</div><div class="label">Usuarios</div></div>
        <div class="stat"><div class="num">{total_premium}</div><div class="label">Premium ativos</div></div>
        <div class="stat"><div class="num">{total_consultas}</div><div class="label">Consultas pendentes</div></div>
        <div class="stat"><div class="num">{fmt_tokens(tk_geral["total"])}</div><div class="label">Tokens usados (total)</div></div>
        <div class="stat"><div class="num">{fmt_brl(tk_geral["custo_brl"])}</div><div class="label">Custo estimado (total)</div></div>
    </div>"""

    rows = ""
    for chave in sorted(chaves):
        telefone  = chave.replace("historico:", "")
        historico = obter_historico(telefone)
        total     = len(historico)
        ultima    = historico[-1]["content"][:80] + "..." if historico else "—"
        premium   = eh_premium(telefone)
        nicho_badge = nicho_badge_html(obter_nicho(telefone))
        _dem = r.get(f"{DEMORA_PREFIX}{telefone}")
        demora_badge = f'<span class="badge badge-pendente">respondeu o oi em {fmt_duracao(_dem)}</span>' if _dem else ""
        if em_humano(telefone):
            demora_badge += '<span class="badge badge-inativo">Com a equipe</span>'
        tk = obter_tokens(telefone)
        tokens_txt = f"{fmt_tokens(tk['total'])} tokens · {fmt_brl(tk['custo_brl'])} (entrada {fmt_tokens(tk['entrada'])} / saida {fmt_tokens(tk['saida'])})"
        badge     = '<span class="badge badge-premium">Premium</span>' if premium else '<span class="badge badge-freemium">Freemium</span>'
        rows += f"""
        <div class="aluno-row">
            <div>
                <div>
                    <a href="/admin/conversa/{telefone}">{telefone}</a>
                    {badge}
                    <span class="badge" style="background:#e0e7ff;color:#4f46e5">{total} msgs</span>
                    {nicho_badge}{demora_badge}
                </div>
                <div class="aluno-info">{tokens_txt}</div>
                <div class="aluno-info">{ultima}</div>
            </div>
            <a href="/admin/apagar/{telefone}" onclick="return confirm('Zerar tudo de {telefone}? Apaga conversa, nicho e consumo. O proximo oi sera como a primeira vez.')">
                <span class="btn btn-danger">Zerar</span>
            </a>
        </div>"""

    if not rows:
        rows = "<p style='color:#888;padding:20px 0'>Nenhum usuario ainda.</p>"

    conteudo = stats + f"""
    <div class="card">
        <h2>Usuarios ({total_usuarios} total)</h2>
        {rows}
    </div>"""

    return HTMLResponse(base_html("Usuarios", conteudo, "usuarios"))


@app.get("/admin/conversa/{telefone}", response_class=HTMLResponse)
def ver_conversa(telefone: str, admin: str = Depends(verificar_admin)):
    historico = obter_historico(telefone)
    assinatura = obter_assinatura(telefone)
    premium = eh_premium(telefone)

    status_badge = '<span class="badge badge-ativo">Premium ativo</span>' if premium else '<span class="badge badge-freemium">Freemium</span>'
    expira = assinatura.get("expira", "")
    expira_txt = f" — expira {expira[:10]}" if expira and premium else ""
    nicho_badge_conv = nicho_badge_html(obter_nicho(telefone))
    tk_conv = obter_tokens(telefone)
    tokens_conv = f"{fmt_tokens(tk_conv['total'])} tokens · {fmt_brl(tk_conv['custo_brl'])} (entrada {fmt_tokens(tk_conv['entrada'])} / saida {fmt_tokens(tk_conv['saida'])})"

    if not historico:
        conteudo = f"""
        <a class="back" href="/admin">← Voltar</a>
        <div class="card"><p>Nenhuma conversa para {telefone}.</p></div>"""
        return HTMLResponse(base_html(telefone, conteudo))

    msgs = ""
    for msg in historico:
        role  = msg["role"]
        texto = msg["content"].replace("\n", "<br>")
        if role == "user":
            msgs += f'<div class="msg usuario"><div class="label">Usuario</div><div class="balao">{texto}</div></div>'
        else:
            msgs += f'<div class="msg agente"><div class="label">{AGENT_NAME}</div><div class="balao">{texto}</div></div>'

    humano = em_humano(telefone)
    if humano:
        caixa_humano = f"""
    <div class="card" style="margin-bottom:12px;border-left:4px solid #dc2626;">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
            <div><b>Com a equipe</b> desde {esc(_hora_sp(humano.get("em")))}. O assistente não responde nem manda
            mensagem para este número até você devolver. Responda pelo WhatsApp da a gente assume.</div>
            <form method="post" action="/admin/conversa/{telefone}/devolver" style="margin:0">
                <button type="submit" class="btn btn-success">Devolver ao assistente</button></form>
        </div>
    </div>"""
    else:
        caixa_humano = f"""
    <div class="card" style="margin-bottom:12px;">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
            <div>O assistente está respondendo esta conversa.</div>
            <form method="post" action="/admin/conversa/{telefone}/assumir" style="margin:0">
                <button type="submit" class="btn btn-warning">Assumir conversa</button></form>
        </div>
    </div>"""

    conteudo = f"""
    <a class="back" href="/admin">← Voltar</a>
    {caixa_humano}
    <div class="card" style="margin-bottom:12px;">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
            <div>{status_badge}{expira_txt} {nicho_badge_conv}</div>
            <div style="display:flex;gap:8px;">
                {"" if premium else f'<a href="/admin/assinaturas/ativar/{telefone}" class="btn btn-success">Ativar Premium</a>'}
                {f'<a href="/admin/assinaturas/desativar/{telefone}" onclick="return confirm(\'Desativar {telefone}?\')" class="btn btn-warning">Desativar</a>' if premium else ""}
            </div>
        </div>
    </div>
    <div class="card">
        <h2>Conversa com {telefone}</h2>
        <div class="total">{len(historico)} mensagens · {tokens_conv}</div>
        <div class="chat">{msgs}</div>
    </div>"""

    return HTMLResponse(base_html(telefone, conteudo))


@app.post("/admin/conversa/{telefone}/assumir")
def admin_assumir_conversa(telefone: str, admin: str = Depends(verificar_admin)):
    assumir_conversa(telefone, admin or "admin")
    return RedirectResponse(url=f"/admin/conversa/{telefone}", status_code=303)


@app.post("/admin/conversa/{telefone}/devolver")
def admin_devolver_conversa(telefone: str, admin: str = Depends(verificar_admin)):
    devolver_conversa(telefone)
    return RedirectResponse(url=f"/admin/conversa/{telefone}", status_code=303)


@app.get("/admin/apagar/{telefone}")
def apagar_historico(telefone: str, admin: str = Depends(verificar_admin)):
    """Zera o numero por completo: o proximo contato e como se fosse a primeira vez.
    (O total geral de tokens do painel nao e alterado: ele representa o gasto real.)"""
    for tel in variantes_telefone(telefone) | {telefone}:
        r.delete(f"historico:{tel}")
        r.delete(f"{NICHO_PREFIX}{tel}")
        r.delete(f"{CONTATO_PEND_PREFIX}{tel}")
        r.delete(f"{DEMORA_PREFIX}{tel}")
        r.delete(f"{LEAD_INFO_PREFIX}{tel}")
        r.delete(f"{PITCH_ENVIADO}{tel}")
        r.delete(f"{TOKENS_PREFIX}{tel}")
        r.delete(f"{CONSULTA_PREFIX}{tel}")
        r.delete(f"{LEAD_PREFIX}{tel}")
        r.delete(f"{FLOW_PREFIX}{tel}")
        r.delete(f"{FUNIL_PREFIX}{tel}")      # nao_contatar fica: "nao quero" e permanente
        r.delete(f"fila:{tel}", f"fila_seq:{tel}", f"fila_t:{tel}")
        r.delete(f"{HUMANO_PREFIX}{tel}")
    return RedirectResponse(url="/admin")

# ============================================================
# PAINEL ADMIN — ASSINATURAS
# ============================================================

def _assinaturas_das_clinicas() -> str:
    """Clinicas que ja pagaram ou assinaram, da mais recente para a mais antiga."""
    import clinicas as CL

    def dia(iso):
        try:
            return datetime.fromisoformat(iso).strftime("%d/%m/%Y")
        except (TypeError, ValueError):
            return ""
    itens = []
    for c in CL.listar_clinicas():
        pags = [p for p in c.get("pagamentos") or [] if not str(p.get("id", "")).startswith("simulado")]
        a = c.get("assinatura") or {}
        if not pags and not a and not c.get("pago_ate"):
            continue
        ult = max(pags, key=lambda p: p.get("em") or "", default={})
        st = CL.situacao(c)
        badge = {"ativa": "badge-ativo", "pendente": "badge-pendente"}.get(st, "badge-inativo")
        info = [f"Último pagamento: {dia(ult.get('em'))}" if ult else "",
                "Renova sozinha no cartão" if a.get("status_mp") == "authorized" else
                (f"Ativa até {dia(c['pago_ate'])}" if st == "ativa" and dia(c.get("pago_ate")) else "")]
        itens.append((ult.get("em") or a.get("iniciada_em") or "", f"""
        <div class="aluno-row">
            <div>
                <div><strong>{esc(c.get("nome") or c["slug"])}</strong> <span class="badge {badge}">{esc(CL.rotulo_situacao(c))}</span></div>
                <div class="aluno-info">{esc(" | ".join(x for x in info if x) or "Sem pagamento registrado")}</div>
            </div>
            <a href="/admin/clinicas/{esc(c["slug"])}" class="btn">Ver clínica</a>
        </div>"""))
    linhas = "".join(h for _, h in sorted(itens, key=lambda x: x[0], reverse=True))
    return (f'<div class="card"><h2>Clínicas ({len(itens)})</h2>'
            + (linhas or "<p style='color:#888;padding:20px 0'>Nenhuma clínica pagou ainda.</p>") + "</div>")


@app.get("/admin/assinaturas", response_class=HTMLResponse)
def painel_assinaturas(admin: str = Depends(verificar_admin), msg: str = ""):
    assinaturas = listar_assinaturas()
    aviso = f'<div class="success">{msg}</div>' if msg else ""

    rows = ""
    for assin in assinaturas:
        tel     = assin.get("telefone", "")
        status  = assin.get("status", "freemium")
        plano   = assin.get("plano", "freemium")
        expira  = assin.get("expira", "")[:10] if assin.get("expira") else "—"
        origem  = assin.get("origem", assin.get("status_mp", "manual"))

        if status == "ativo":
            badge = '<span class="badge badge-ativo">Ativo</span>'
        elif status == "inativo":
            badge = '<span class="badge badge-inativo">Inativo</span>'
        else:
            badge = '<span class="badge badge-freemium">Freemium</span>'

        btns = ""
        if status != "ativo":
            btns += f'<a href="/admin/assinaturas/ativar/{tel}" class="btn btn-success" style="margin-right:6px">Ativar</a>'
        if status == "ativo":
            btns += f'<a href="/admin/assinaturas/desativar/{tel}" onclick="return confirm(\'Desativar {tel}?\')" class="btn btn-warning" style="margin-right:6px">Desativar</a>'
        btns += f'<a href="/admin/assinaturas/apagar/{tel}" onclick="return confirm(\'Remover {tel}?\')" class="btn btn-danger">Remover</a>'

        rows += f"""
        <div class="aluno-row">
            <div>
                <div><strong>{tel}</strong> {badge} <span class="badge" style="background:#e0e7ff;color:#4f46e5">{plano}</span></div>
                <div class="aluno-info">Expira: {expira} | Origem: {origem}</div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">{btns}</div>
        </div>"""

    if not rows:
        rows = "<p style='color:#888;padding:20px 0'>Nenhuma assinatura ainda. Elas aparecem aqui apos o primeiro pagamento ou ativacao manual.</p>"

    conteudo = f"""
    {aviso}
    {_assinaturas_das_clinicas()}
    <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
            <h2>Sistema antigo, por telefone ({len(assinaturas)})</h2>
            <a href="/admin/assinaturas/nova" class="btn btn-primary">+ Ativar manualmente</a>
        </div>
        {rows}
    </div>"""

    return HTMLResponse(base_html("Assinaturas", conteudo, "assinaturas"))


@app.get("/admin/assinaturas/nova", response_class=HTMLResponse)
def nova_assinatura_get(admin: str = Depends(verificar_admin)):
    conteudo = """
    <a class="back" href="/admin/assinaturas">← Voltar</a>
    <div class="card">
        <h2>Ativar assinatura manualmente</h2>
        <p style="font-size:13px;color:#888;margin-bottom:16px;">
            Use para ativar um usuario que pagou por fora, por cortesia ou para testes.
        </p>
        <form method="post" action="/admin/assinaturas/nova">
            <div style="margin-bottom:12px;">
                <label style="font-size:13px;color:#555;display:block;margin-bottom:6px;">Telefone (com DDI, ex: 5511999998888)</label>
                <input type="text" name="telefone" required placeholder="5511999998888">
            </div>
            <div style="margin-bottom:12px;">
                <label style="font-size:13px;color:#555;display:block;margin-bottom:6px;">Dias de acesso</label>
                <input type="number" name="dias" value="30" min="1" max="365" style="width:120px;padding:10px;border:1px solid #ddd;border-radius:8px;">
            </div>
            <button type="submit" class="btn btn-primary">Ativar acesso</button>
        </form>
    </div>"""
    return HTMLResponse(base_html("Nova Assinatura", conteudo, "assinaturas"))


@app.post("/admin/assinaturas/nova")
async def nova_assinatura_post(
    telefone: str = Form(...),
    dias: int = Form(30),
    admin: str = Depends(verificar_admin)
):
    dados = {
        "telefone": telefone,
        "status": "ativo",
        "plano": "premium",
        "origem": "manual",
        "data_inicio": datetime.now().isoformat(),
        "expira": (datetime.now() + timedelta(days=dias)).isoformat()
    }
    salvar_assinatura(telefone, dados)
    print(f"ASSINATURA MANUAL: {telefone} por {dias} dias")
    return RedirectResponse(url="/admin/assinaturas?msg=Assinatura+ativada+com+sucesso!", status_code=303)


@app.get("/admin/assinaturas/ativar/{telefone}")
def ativar_assinatura(telefone: str, admin: str = Depends(verificar_admin)):
    assinatura = obter_assinatura(telefone)
    assinatura["status"] = "ativo"
    assinatura["plano"]  = "premium"
    assinatura["expira"] = (datetime.now() + timedelta(days=35)).isoformat()
    assinatura["origem"] = assinatura.get("origem", "manual")
    salvar_assinatura(telefone, assinatura)
    return RedirectResponse(url="/admin/assinaturas?msg=Usuario+ativado!")


@app.get("/admin/assinaturas/desativar/{telefone}")
def desativar_assinatura(telefone: str, admin: str = Depends(verificar_admin)):
    assinatura = obter_assinatura(telefone)
    assinatura["status"] = "inativo"
    salvar_assinatura(telefone, assinatura)
    return RedirectResponse(url="/admin/assinaturas?msg=Usuario+desativado!")


@app.get("/admin/assinaturas/apagar/{telefone}")
def apagar_assinatura(telefone: str, admin: str = Depends(verificar_admin)):
    r.delete(f"{ASSINATURA_PREFIX}{telefone}")
    return RedirectResponse(url="/admin/assinaturas")

# ============================================================
# PAINEL ADMIN — CONSULTAS
# ============================================================

@app.get("/admin/consultas", response_class=HTMLResponse)
def painel_consultas(admin: str = Depends(verificar_admin)):
    consultas = listar_consultas()
    pendentes = [c for c in consultas if not c.get("atendido")]
    atendidas = [c for c in consultas if c.get("atendido")]

    def render_rows(lista, mostrar_btn=True):
        if not lista:
            return "<p style='color:#888;padding:12px 0'>Nenhuma.</p>"
        rows = ""
        for c in lista:
            tel  = c.get("telefone", "")
            nome = c.get("nome", "—")
            data = c.get("data", "—")
            btn  = f'<a href="/admin/consultas/atender/{tel}" class="btn btn-success">Marcar como atendido</a>' if mostrar_btn else '<span style="font-size:12px;color:#16a34a">✓ Atendido</span>'
            rows += f"""
            <div class="aluno-row">
                <div>
                    <div><strong>{tel}</strong></div>
                    <div class="aluno-info">Mensagem: {nome} | Data: {data}</div>
                </div>
                {btn}
            </div>"""
        return rows

    conteudo = f"""
    <div class="card">
        <h2>Interessados em Consulta — Pendentes ({len(pendentes)})</h2>
        {render_rows(pendentes, True)}
    </div>
    <div class="card">
        <h2>Ja Atendidos ({len(atendidas)})</h2>
        {render_rows(atendidas, False)}
    </div>"""

    return HTMLResponse(base_html("Consultas", conteudo, "consultas"))


@app.get("/admin/consultas/atender/{telefone}")
def atender_consulta(telefone: str, admin: str = Depends(verificar_admin)):
    marcar_consulta_atendida(telefone)
    return RedirectResponse(url="/admin/consultas")

# ============================================================
# PAINEL ADMIN — EDITAR PROMPT
# ============================================================

@app.get("/admin/prompt", response_class=HTMLResponse)
def ver_prompt_antigo(admin: str = Depends(verificar_admin)):
    conteudo = f"""
    <div class="card">
        <h2>Prompt antigo (fora de uso)</h2>
        <p style="font-size:14px;margin-bottom:16px;">
            Desde 28/12/2026 ninguém responde com este texto. O número de vendas usa as Partes 1, 2 e 3, que ficam em
            <a href="/admin/nichos">Nichos</a>. O texto fica aqui só para consulta e não dá para editar.
        </p>
        <textarea readonly>{esc(prompt_antigo())}</textarea>
        <br><br>
        <a href="/admin/prompt/baixar" class="btn">Baixar (.txt)</a>
    </div>"""
    return HTMLResponse(base_html("Prompt antigo", conteudo, "prompt"))


def _texto_para_baixar(texto: str, nome_arquivo: str, baixar: bool = True) -> PlainTextResponse:
    """Texto puro; com baixar=True o navegador salva como arquivo .txt."""
    headers = {"Content-Disposition": f'attachment; filename="{nome_arquivo}"'} if baixar else {}
    return PlainTextResponse(texto, headers=headers)


@app.get("/admin/prompt/baixar")
def baixar_prompt(admin: str = Depends(verificar_admin)):
    return _texto_para_baixar(prompt_antigo(), "prompt_antigo.txt")


# ============================================================
# PAINEL ADMIN — ARQUIVOS DE REFERENCIA
# ============================================================

@app.get("/admin/arquivos", response_class=HTMLResponse)
async def painel_arquivos(admin: str = Depends(verificar_admin), salvo: str = "", msg: str = ""):
    arquivos = listar_arquivos()
    aviso = ""
    if msg:
        aviso = f'<div class="success">{esc(msg)}</div>'
    elif salvo == "1":
        aviso = '<div class="success">Arquivo salvo com sucesso!</div>'

    rows = ""
    for arq in arquivos:
        kb = round(arq["tamanho"] / 1024, 1)
        nome_arq = arq["nome"]
        if nome_arq.startswith(NICHO_ARQUIVO_PREFIX):
            continue   # roteiros de nicho ficam em /admin/nichos (Parte 2)
        rows += f"""
        <div class="aluno-row">
            <div>
                <div><strong>[{nome_arq}]</strong> &nbsp;<span style="font-size:12px;color:#888;">{kb} KB</span></div>
                <div class="aluno-info">Use [{nome_arq}] na Parte 1 para referenciar este arquivo</div>
            </div>
            <div style="display:flex;gap:6px">
                <a href="/admin/arquivos/ver/{nome_arq}" target="_blank" class="btn">Ver</a>
                <a href="/admin/arquivos/ver/{nome_arq}?baixar=1" class="btn">Baixar</a>
                <a href="/admin/arquivos/apagar/{nome_arq}" onclick="return confirm('Apagar {nome_arq}?')">
                    <span class="btn btn-danger">Apagar</span>
                </a>
            </div>
        </div>"""

    if not rows:
        rows = "<p style='color:#888;padding:12px 0'>Nenhum arquivo ainda.</p>"

    conteudo = f"""
    {aviso}
    <div class="card">
        <h2>Arquivos de Referencia</h2>
        <p style="font-size:13px;color:#888;margin-bottom:16px;">
            Faca upload de PDFs ou arquivos de texto. Depois use <code>[nome]</code> na Parte 1.
            Os roteiros de cada nicho (Parte 2) ficam em <a href="/admin/nichos">Nichos</a>.
        </p>
        {rows}
    </div>
    <div class="card">
        <h2>Enviar Arquivos</h2>
        <p style="font-size:13px;color:#888;margin-bottom:12px;">
            Selecione quantos arquivos quiser (PDF, TXT ou MD). O nome de cada um vira o nome de referencia:
            <code>tabela_precos.txt</code> vira <code>[tabela_precos]</code>. Se ja existir um com o mesmo nome, ele e substituido.
            Arquivo com nome comecando por <code>nicho_</code> e ignorado: suba a Parte 2 em <a href="/admin/nichos">Nichos</a>.
        </p>
        <form method="post" action="/admin/arquivos" enctype="multipart/form-data">
            <div style="margin-bottom:16px;">
                <input type="file" name="arquivos" accept=".pdf,.txt,.md" multiple required style="font-size:14px;">
            </div>
            <button type="submit" class="btn btn-primary">Enviar todos</button>
        </form>
    </div>"""

    return HTMLResponse(base_html("Arquivos", conteudo, "arquivos"))


def _extrair_texto_arquivo(filename: str, conteudo_bytes: bytes) -> str:
    if filename.lower().endswith(".pdf"):
        try:
            import pdfplumber
            with pdfplumber.open(io.BytesIO(conteudo_bytes)) as pdf:
                paginas = [p.extract_text() for p in pdf.pages[:30] if p.extract_text()]
            return "\n\n".join(paginas)
        except Exception as e:
            return f"[Erro ao ler PDF: {e}]"
    try:
        return conteudo_bytes.decode("utf-8")
    except Exception:
        return conteudo_bytes.decode("latin-1", errors="ignore")


@app.post("/admin/arquivos")
async def upload_arquivo(
    arquivos: list[UploadFile] = File(...),
    admin: str = Depends(verificar_admin)
):
    novos, substituidos, vazios, ignorados_nicho = 0, 0, 0, 0
    for arq in arquivos:
        if not arq.filename:
            continue
        conteudo_bytes = await arq.read()
        texto = _extrair_texto_arquivo(arq.filename, conteudo_bytes)
        if not texto.strip():
            vazios += 1
            continue
        base = arq.filename.rsplit(".", 1)[0] if "." in arq.filename else arq.filename
        nome_seguro = re.sub(r"[^a-zA-Z0-9_\-]", "", base).lower() or "arquivo"
        if nome_seguro.startswith(NICHO_ARQUIVO_PREFIX):
            ignorados_nicho += 1
            continue
        if obter_arquivo(nome_seguro) is not None:
            substituidos += 1
        else:
            novos += 1
        salvar_arquivo(nome_seguro, texto)
    partes = [f"{novos} novo(s)", f"{substituidos} substituido(s)"]
    if vazios:
        partes.append(f"{vazios} vazio(s) ignorado(s)")
    if ignorados_nicho:
        partes.append(f"{ignorados_nicho} de nicho ignorado(s): suba em Nichos")
    return RedirectResponse(url="/admin/arquivos?msg=" + quote("Enviados: " + ", ".join(partes)), status_code=303)


@app.get("/admin/arquivos/ver/{nome}")
def ver_arquivo(nome: str, baixar: int = 0, admin: str = Depends(verificar_admin)):
    conteudo = obter_arquivo(nome)
    if conteudo is None:
        raise HTTPException(status_code=404, detail="Arquivo nao encontrado")
    return _texto_para_baixar(conteudo, f"{nome}.txt", baixar=bool(baixar))


@app.get("/admin/arquivos/apagar/{nome}")
def apagar_arquivo_rota(nome: str, admin: str = Depends(verificar_admin)):
    apagar_arquivo(nome)
    return RedirectResponse(url="/admin/arquivos")

# ============================================================
# PAINEL ADMIN — LEADS
# ============================================================

def _redir_leads(msg: str = ""):
    url = "/admin/leads" + (f"?msg={quote(msg)}" if msg else "")
    return RedirectResponse(url=url, status_code=303)


@app.get("/admin/leads", response_class=HTMLResponse)
def painel_leads(admin: str = Depends(verificar_admin), msg: str = ""):
    leads     = listar_leads()
    pendentes = [l for l in leads if l.get("status") != "enviado"]
    enviados  = sorted([l for l in leads if l.get("status") == "enviado"],
                       key=lambda l: l.get("enviado_em", ""), reverse=True)
    aviso = f'<div class="success">{esc(msg)}</div>' if msg else ""
    agora = datetime.now()

    na_fila = set(EI.fila())
    rows_pend = ""
    for l in pendentes:
        tel  = esc(l.get("telefone", ""))
        nome = esc(l.get("nome") or "(sem nome)")
        if l.get("telefone") in na_fila:
            selo = ' <span class="badge badge-pendente">na fila</span>'
            botao = f'<form method="post" action="/admin/leads/fila/tirar/{tel}"><button type="submit" class="btn">Tirar da fila</button></form>'
        else:
            selo = ""
            botao = f'<form method="post" action="/admin/leads/oi/{tel}"><button type="submit" class="btn btn-primary">Enviar isca</button></form>'
        rows_pend += f"""
        <div class="aluno-row">
            <div><strong>{nome}</strong> <span class="badge badge-freemium">{tel}</span>{selo}{nicho_lead_badge(l)}{lead_detalhes_html(l)}</div>
            <div style="display:flex;gap:6px">
                <a href="/admin/leads/editar/{tel}" class="btn">Editar</a>
                {botao}
                <form method="post" action="/admin/leads/remover/{tel}" onsubmit="return confirm('Remover este lead?')"><button type="submit" class="btn btn-danger">Remover</button></form>
            </div>
        </div>"""
    if not rows_pend:
        rows_pend = "<p style='color:#888;padding:12px 0'>Nenhum lead pendente. Importe uma lista acima.</p>"

    rows_env = ""
    for l in enviados:
        tel  = esc(l.get("telefone", ""))
        nome = esc(l.get("nome") or "(sem nome)")
        try:
            ha = fmt_duracao((agora - datetime.fromisoformat(l["enviado_em"])).total_seconds())
        except Exception:
            ha = "?"
        _, _flx = obter_flow(l.get("telefone", ""))
        extra_flow = " · toque de 24h enviado" if (_flx or {}).get("fase") == "toque24" else ""
        rows_env += f"""
        <div class="aluno-row">
            <div>
                <div><strong>{nome}</strong> <span class="badge badge-freemium">{tel}</span> <span class="badge badge-pendente">aguardando resposta</span>{nicho_lead_badge(l)}</div>
                <div class="aluno-info">isca enviada ha {ha}{extra_flow}</div>
            </div>
            <div style="display:flex;gap:6px">
                <a href="/admin/leads/editar/{tel}" class="btn">Editar</a>
                <form method="post" action="/admin/leads/remover/{tel}" onsubmit="return confirm('Remover este lead?')"><button type="submit" class="btn btn-danger">Remover</button></form>
            </div>
        </div>"""
    if not rows_env:
        rows_env = "<p style='color:#888;padding:12px 0'>Nenhuma isca aguardando resposta.</p>"

    conteudo = f"""
    {aviso}
    <div class="stats">
        <div class="stat"><div class="num">{len(pendentes)}</div><div class="label">Pendentes</div></div>
        <div class="stat"><div class="num">{len(enviados)}</div><div class="label">Aguardando resposta</div></div>
    </div>

    {envio_html()}

    {funil_html()}

    <div class="card">
        <h2>Importar leads</h2>
        <p style="font-size:13px;color:#888;margin-bottom:12px;">
            Cole uma lista, um por linha. Formato completo: <code>nome ; numero ; nicho</code>
            (ex: <code>Dr Joao ; 11 99999-8888 ; dentista</code>). Tambem vale so o numero, ou nome e numero.
            Com o nicho informado, o bot ja entra na demo daquela area e chama a pessoa pelo nome.
            Numeros ja importados ou que ja conversaram sao ignorados.
        </p>
        <form method="post" action="/admin/leads/importar">
            <textarea name="texto" style="min-height:130px" placeholder="Dr Joao ; 11 99999-8888 ; dentista&#10;Ana ; (51) 98888-7777 ; nutricionista&#10;5511977776666"></textarea>
            <br><br>
            <button type="submit" class="btn btn-primary">Importar</button>
        </form>
    </div>

    <div class="card">
        <h2>Zerar banco</h2>
        <p style="font-size:13px;color:#888;margin-bottom:10px;">Apaga todos os leads, usuarios, conversas e contadores de tokens, para recomecar os testes do zero. Mantem o prompt, os arquivos de nicho e os textos.</p>
        <form method="post" action="/admin/zerar-banco" onsubmit="return confirm('Apagar TODOS os leads, usuarios e conversas? Nao tem volta.')">
            <button type="submit" class="btn btn-danger">Zerar banco</button>
        </form>
    </div>

    <div class="card">
        <h2>Pendentes ({len(pendentes)})</h2>
        {rows_pend}
    </div>

    <div class="card">
        <h2>Isca enviada — aguardando resposta ({len(enviados)})</h2>
        <p style="font-size:13px;color:#888;margin-bottom:8px;">Quando a pessoa responde, ela sai daqui e aparece em Usuarios.</p>
        {rows_env}
    </div>"""
    return HTMLResponse(base_html("Leads", conteudo, "leads"))


@app.post("/admin/leads/importar")
async def leads_importar(texto: str = Form(""), admin: str = Depends(verificar_admin)):
    res = importar_leads(texto)
    return _redir_leads(f"{res['importados']} importados, {res['duplicados']} ja existiam, {res['invalidos']} invalidos")


@app.post("/admin/leads/oi/{tel}")
async def leads_oi(tel: str, admin: str = Depends(verificar_admin)):
    lead = obter_lead(tel)
    if not lead or lead.get("status") == "enviado":
        return _redir_leads("Lead nao encontrado ou a isca ja foi enviada")
    if esta_bloqueado(lead["telefone"]):
        return _redir_leads("Este numero pediu para nao receber mensagens. Nada foi enviado.")
    tel = lead["telefone"]
    EI.entrar_na_fila(tel, datetime.now().timestamp())
    enviado = await _enviar_proxima_isca()
    nome = lead.get("nome") or tel
    if enviado == tel:
        return _redir_leads(f"Isca enviada para {nome}")
    if tel not in EI.fila():
        return _redir_leads("Nao consegui enviar. Os envios foram pausados: confira se o WhatsApp esta conectado."
                            if EI.pausa() else "Este lead nao pode receber a isca agora: ja conversa com a equipe.")
    return _redir_leads(f"{nome} entrou na fila. {_situacao_envio()}")


async def _enviar_proxima_isca() -> str | None:
    """Manda no maximo uma isca da fila, se a pausa, o limite do dia, o horario do lead e o intervalo deixarem.
    Devolve o telefone de quem recebeu."""
    if EI.pausa() or not horario_comercial():
        return None
    hoje = agora_brasilia().date()
    if EI.enviadas_no_dia(hoje) >= EI.config()["limite_dia"]:
        return None
    for tel in EI.fila():
        async with _lock_conversa(tel):
            lead = obter_lead(tel)             # some quando a pessoa escreve antes da isca
            if not lead or lead.get("status") == "enviado" or esta_bloqueado(tel) or em_humano(tel):
                EI.sair_da_fila(tel)
                continue
            if not lead_aberto(tel):
                continue
            if not EI.pegar_vez():
                return None
            if not EI.sair_da_fila(tel):
                continue
            EI.contar(hoje)                    # conta antes de enviar: na duvida, manda de menos
            return tel if await _enviar_isca(lead) else None
    return None


async def _enviar_isca(lead: dict) -> bool:
    tel = lead["telefone"]
    texto_isca = montar_oi_texto(lead)
    if not await enviar_whatsapp(tel, texto_isca):
        EI.pausar(f"a isca para {lead.get('nome') or tel} não saiu")
        await _avisar_equipe(f"A isca para {lead.get('nome') or tel} não saiu e os envios da prospecção foram pausados. "
                             "Confira a conexão do WhatsApp e retome em Leads.", "Iscas pausadas")
        return False
    lead["status"]     = "enviado"
    lead["enviado_em"] = datetime.now().isoformat()
    salvar_lead(lead)
    mudar_status(tel, "enviado")
    salvar_flow(f"{FLOW_PREFIX}{tel}", {
        "fase": "isca", "enviado_em": lead["enviado_em"], "enviado_br": agora_brasilia().isoformat(),
        "isca_texto": texto_isca, "tempos": [], "trocas": 0, "nicho": nicho_do_lead(lead)})
    return True


def _situacao_envio() -> str:
    """Por que a proxima isca ainda nao saiu, em uma frase."""
    if EI.pausa():
        return f"Envios pausados: {EI.pausa()}."
    if EI.enviadas_no_dia(agora_brasilia().date()) >= EI.config()["limite_dia"]:
        return "O limite de hoje já foi usado: a fila segue no próximo dia útil."
    if not horario_comercial():
        return "Fora do horário comercial: a fila segue no próximo dia útil, a partir das 8h."
    seg = EI.segundos_ate_a_vez()
    if seg:
        return f"O próximo envio pode sair em cerca de {seg // 60 + 1} min."
    if EI.fila():
        return "Quem está na fila está fechado agora: sai quando abrir."
    return "Pronto para enviar."


def envio_html() -> str:
    c = EI.config()
    pausado = EI.pausa()
    acao, botao, cor = ("retomar", "Retomar envios", "btn-success") if pausado else ("pausar", "Pausar envios", "btn-warning")
    return f"""
    <div class="card">
        <h2>Envio das iscas</h2>
        <p style="margin-bottom:10px"><strong>Hoje: {EI.enviadas_no_dia(agora_brasilia().date())} de {c['limite_dia']}</strong> · Na fila: {len(EI.fila())} · {esc(_situacao_envio())}</p>
        <form method="post" action="/admin/leads/envio" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
            <label>Iscas por dia<input type="number" name="limite_dia" min="0" max="{EI.LIMITE_MAXIMO}" value="{c['limite_dia']}"></label>
            <label>Intervalo mínimo (min)<input type="number" name="min_minutos" min="2" max="120" value="{c['min_minutos']}"></label>
            <label>Intervalo máximo (min)<input type="number" name="max_minutos" min="4" max="240" value="{c['max_minutos']}"></label>
            <button type="submit" class="btn btn-primary">Salvar</button>
        </form>
        <form method="post" action="/admin/leads/envio/{acao}" style="margin-top:10px"><button type="submit" class="btn {cor}">{botao}</button></form>
        <p style="font-size:13px;color:#888;margin-top:10px;">"Enviar isca" põe o lead na fila. Sai uma por vez, com intervalo sorteado, em dia útil das 8h às 19h e dentro do horário do lead. O toque de 24h e os lembretes usam o mesmo intervalo, mas não contam no limite. A pausa para tudo isso; as respostas a quem escreve continuam.</p>
    </div>"""


@app.post("/admin/leads/envio")
async def leads_envio(limite_dia: int = Form(...), min_minutos: int = Form(...), max_minutos: int = Form(...),
                      admin: str = Depends(verificar_admin)):
    c = EI.salvar_config(limite_dia, min_minutos, max_minutos)
    return _redir_leads(f"Salvo: {c['limite_dia']} iscas por dia, intervalo de {c['min_minutos']} a {c['max_minutos']} min")


@app.post("/admin/leads/envio/pausar")
async def leads_envio_pausar(admin: str = Depends(verificar_admin)):
    EI.pausar("pausado no painel")
    return _redir_leads("Envios pausados")


@app.post("/admin/leads/envio/retomar")
async def leads_envio_retomar(admin: str = Depends(verificar_admin)):
    EI.retomar()
    return _redir_leads("Envios retomados")


@app.post("/admin/leads/fila/tirar/{tel}")
async def leads_fila_tirar(tel: str, admin: str = Depends(verificar_admin)):
    EI.sair_da_fila(tel)
    return _redir_leads("Lead fora da fila")


LEADS_API_KEY = os.environ.get("LEADS_API_KEY", "")
LEAD_CAMPOS_EXTRAS = ("cidade", "endereco", "site", "instagram", "horario", "avaliacao", "maps_url", "coletado_em",
                      "place_id", "data_id")
LEAD_CAMPOS_COMPLETAVEIS = ("horario", "instagram", "place_id", "data_id")
# IDs do Google dentro do link do Maps. So valem inteiros: o delimitador depois do ID garante que
# o link nao foi cortado no meio dele (leads antigos tinham o link cortado em 200 caracteres).
_RE_PLACE_ID = re.compile(r"!19s(ChIJ[A-Za-z0-9_\-]+)(?=[!?&#/])")
_RE_DATA_ID = re.compile(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)(?=!)")


def _verificar_chave_leads(request: Request):
    if not LEADS_API_KEY:
        raise HTTPException(status_code=503, detail="LEADS_API_KEY nao configurada no servidor")
    if not secrets.compare_digest(request.headers.get("x-api-key", "").encode(), LEADS_API_KEY.encode()):
        raise HTTPException(status_code=401, detail="chave invalida")


async def _itens_do_corpo(request: Request) -> list:
    try:
        corpo = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON invalido")
    if isinstance(corpo, dict) and isinstance(corpo.get("leads"), list):
        return corpo["leads"]
    if isinstance(corpo, list):
        return corpo
    return [corpo]


def ids_do_google(dados: dict) -> list:
    """IDs do Google do lugar: place_id ('ChIJ...') e data_id ('0x...:0x...'), dos campos
    ou de dentro do link do Maps. Devolve como ['place_id:...', 'data_id:...']."""
    url = str(dados.get("maps_url") or "")
    ids = []
    pid = str(dados.get("place_id") or "").strip()
    if not pid:
        m = _RE_PLACE_ID.search(url)
        pid = m.group(1) if m else ""
    if pid:
        ids.append(f"place_id:{pid}")
    did = str(dados.get("data_id") or "").strip()
    if not did:
        m = _RE_DATA_ID.search(url)
        did = m.group(1) if m else ""
    if did:
        ids.append(f"data_id:{did}")
    return ids


def completar_leads_existentes(itens: list, simular: bool = False) -> dict:
    """Completa horario, instagram e os IDs do Google de leads que JA existem, casando pelo ID do Google.
    Nunca cria lead e nunca troca um valor que ja esteja preenchido."""
    indice = {}
    for lead in listar_leads():
        for i in ids_do_google(lead):
            indice.setdefault(i, lead.get("telefone"))
    res = {"recebidos": len(itens), "atualizados": 0, "sem_mudanca": 0, "nao_encontrados": 0, "invalidos": 0}
    for it in itens[:2000]:
        ids = ids_do_google(it) if isinstance(it, dict) else []
        if not ids:
            res["invalidos"] += 1
            continue
        tel = next((indice[i] for i in ids if i in indice), None)
        lead = obter_lead(tel) if tel else None   # le de novo, para nao sobrescrever mudanca recente
        if not lead:
            res["nao_encontrados"] += 1
            continue
        mudou = False
        for k in LEAD_CAMPOS_COMPLETAVEIS:
            v = str(it.get(k) or "").strip()[:200]
            if k in (lead.get("editado_manual") or []):
                continue                      # campo mexido no painel: o scraper nao mexe, nem se foi apagado
            if v and not str(lead.get(k) or "").strip():
                lead[k] = v
                mudou = True
        if mudou:
            res["atualizados"] += 1
            if not simular:
                salvar_lead(lead)
        else:
            res["sem_mudanca"] += 1
    return res


@app.post("/api/leads")
async def api_leads(request: Request):
    """Recebe leads de fora (ex: scraper). Header X-API-Key = variavel LEADS_API_KEY.
    Corpo JSON: um lead, uma lista, ou {"leads": [...]}.
    Campos: nome, telefone, nicho, cidade, endereco, site, instagram, horario, avaliacao, maps_url."""
    _verificar_chave_leads(request)
    itens = await _itens_do_corpo(request)
    res = {"recebidos": len(itens), "importados": 0, "duplicados": 0, "invalidos": 0}
    for it in itens[:2000]:
        if not isinstance(it, dict):
            res["invalidos"] += 1
            continue
        tel = normalizar_telefone(str(it.get("telefone") or it.get("phone") or ""))
        if not tel:
            res["invalidos"] += 1
            continue
        resultado = adicionar_lead(
            str(it.get("nome") or ""), tel, str(it.get("nicho") or "dentista"),
            {k: it.get(k) for k in LEAD_CAMPOS_EXTRAS}, via="api")
        res[{"ok": "importados", "duplicado": "duplicados"}.get(resultado, "invalidos")] += 1
    print(f"API LEADS: {res}")
    return res


@app.post("/api/leads/atualizar")
async def api_leads_atualizar(request: Request, simular: bool = False):
    """Completa horario, instagram, place_id e data_id de leads ja importados. Mesmo header X-API-Key do /api/leads.
    Cada item: place_id e/ou data_id (ou o maps_url), horario, instagram.
    Casa pelo ID do Google; nunca cria lead; so preenche campo vazio. ?simular=1 conta sem gravar."""
    _verificar_chave_leads(request)
    itens = await _itens_do_corpo(request)
    res = completar_leads_existentes(itens, simular=simular)
    res["simulacao"] = simular
    print(f"API LEADS ATUALIZAR: {res}")
    return res


@app.post("/admin/zerar-banco")
async def zerar_banco(admin: str = Depends(verificar_admin)):
    """Apaga leads, usuarios, conversas, fluxos e contadores (inclusive o total de tokens).
    Mantem prompt, arquivos de nicho, textos e configuracoes, agenda e assinaturas."""
    padroes = ["historico:*", "nicho:*", "contato_pendente:*", "demora:*", "lead_info:*", "lead:*",
               "pitch_enviado:*", "tokens:*", "consulta:*", "flow:*", "fila:*", "fila_seq:*", "fila_t:*",
               "funil:*", EI.FILA_KEY]   # nao_contatar:* fica: "nao quero" e permanente
    total = 0
    for padrao in padroes:
        for chave in r.keys(padrao):
            r.delete(chave)
            total += 1
    return _redir_leads(f"Banco zerado ({total} registros apagados). Prompt, arquivos e textos foram mantidos.")


@app.post("/admin/leads/remover/{tel}")
async def leads_remover(tel: str, admin: str = Depends(verificar_admin)):
    apagar_lead(tel)
    for v in variantes_telefone(tel):
        r.delete(f"{FLOW_PREFIX}{v}")
        r.delete(f"{FUNIL_PREFIX}{v}")
    return _redir_leads("Lead removido")


@app.post("/admin/leads/status/{tel}")
async def leads_status(tel: str, status: str = Form(""), admin: str = Depends(verificar_admin)):
    """Muda o status do funil na mao (ex: 'testando', 'pagou', 'nao_quero')."""
    if status not in FUNIL_STATUS:
        return _redir_leads("Status invalido")
    if status == "nao_quero":
        bloquear_contato(tel, "marcado no painel")
    else:
        mudar_status(tel, status, "marcado no painel", forcar=True)
    return _redir_leads(f"Status: {FUNIL_STATUS[status][0]}")


# Campos que o painel deixa editar. Telefone nao (e a chave do lead e da conversa);
# IDs do Google so aparecem (sao eles que casam as atualizacoes do scraper).
LEAD_CAMPOS_EDITAVEIS = (
    ("nome", "Nome"), ("nicho_texto", "Nicho"), ("cidade", "Cidade"), ("endereco", "Endereço"),
    ("horario", "Horário de funcionamento"), ("instagram", "Instagram"), ("site", "Site"),
    ("avaliacao", "Nota no Google"), ("maps_url", "Link do Maps"),
)


def _registro_editavel(tel: str):
    """Devolve (chave no Redis, dados) do lead: lead:<tel> enquanto nao respondeu, lead_info:<tel> depois."""
    for v in variantes_telefone(tel):
        for prefixo in (LEAD_PREFIX, LEAD_INFO_PREFIX):
            dados = r.get(f"{prefixo}{v}")
            if dados:
                try:
                    return f"{prefixo}{v}", json.loads(dados)
                except Exception:
                    pass
    return None, None


@app.get("/admin/leads/editar/{tel}", response_class=HTMLResponse)
def leads_editar(tel: str, admin: str = Depends(verificar_admin)):
    chave, lead = _registro_editavel(tel)
    if not lead:
        return _redir_leads("Lead nao encontrado")
    campos = ""
    for k, rot in LEAD_CAMPOS_EDITAVEIS:
        v = esc(str(lead.get(k) or ""))
        if k in ("endereco", "horario", "maps_url"):
            campo = f'<textarea name="{k}" style="min-height:70px;font-family:inherit">{v}</textarea>'
        else:
            campo = f'<input type="text" name="{k}" value="{v}">'
        campos += f'<label style="display:block;margin:12px 0 4px;font-weight:600">{rot}</label>{campo}'
    ids = " · ".join(f"{k}: {esc(str(lead[k]))}" for k in ("place_id", "data_id") if lead.get(k)) or "nenhum"
    editados = ", ".join(dict(LEAD_CAMPOS_EDITAVEIS).get(k, k) for k in (lead.get("editado_manual") or []))
    conteudo = f"""
    <div class="card">
        <h2>Editar lead</h2>
        <p style="font-size:13px;color:#888;margin-bottom:8px;">Telefone: <strong>{esc(lead.get("telefone") or tel)}</strong> (não muda: é a chave do lead e da conversa).<br>
        IDs do Google: {ids}<br>
        Campo que você muda aqui não é mais trocado pelo robô do Maps, nem se ficar vazio.{f"<br>Já editados à mão: {esc(editados)}" if editados else ""}</p>
        <form method="post" action="/admin/leads/editar/{esc(tel)}">
            {campos}
            <br><br>
            <button type="submit" class="btn btn-primary">Salvar</button>
            <a href="/admin/leads" class="btn">Cancelar</a>
        </form>
    </div>"""
    return HTMLResponse(base_html("Editar lead", conteudo, "leads"))


@app.post("/admin/leads/editar/{tel}")
async def leads_editar_salvar(tel: str, request: Request, admin: str = Depends(verificar_admin)):
    form = await request.form()
    chave, lead = _registro_editavel(tel)
    if not lead:
        return _redir_leads("Lead nao encontrado")
    mudados = []
    for k, _ in LEAD_CAMPOS_EDITAVEIS:
        if k not in form:
            continue
        novo = str(form.get(k) or "").strip()[:1000 if k == "maps_url" else 200]
        if novo != str(lead.get(k) or "").strip():
            if novo:
                lead[k] = novo
            else:
                lead.pop(k, None)
            mudados.append(k)
    if not mudados:
        return _redir_leads("Nada mudou")
    lead["editado_manual"] = sorted(set(lead.get("editado_manual") or []) | set(mudados))
    lead["editado_em"] = datetime.now().isoformat()
    r.set(chave, json.dumps(lead))
    f = obter_funil(tel)
    if f and ({"nome", "cidade"} & set(mudados)):
        f["nome"], f["cidade"] = lead.get("nome", ""), lead.get("cidade", "")
        salvar_funil(f)
    return _redir_leads(f"Lead salvo ({len(mudados)} campo" + ("s" if len(mudados) != 1 else "") + " alterado"
                        + ("s" if len(mudados) != 1 else "") + ")")


@app.post("/admin/leads/desbloquear/{tel}")
async def leads_desbloquear(tel: str, admin: str = Depends(verificar_admin)):
    desbloquear_contato(tel)
    mudar_status(tel, "respondeu", "desbloqueado no painel", forcar=True)
    return _redir_leads("Numero desbloqueado")


def listar_funil() -> list:
    """Todos os contatos do funil, incluindo leads antigos (de antes do funil existir)."""
    itens, vistos = [], set()
    for chave in r.keys(f"{FUNIL_PREFIX}*"):
        try:
            f = json.loads(r.get(chave) or "{}")
        except Exception:
            continue
        if f.get("telefone"):
            itens.append(f)
            vistos.add(f["telefone"])
    for lead in listar_leads():
        if lead.get("telefone") and lead["telefone"] not in vistos:
            itens.append(_funil_novo(lead["telefone"]))
            vistos.add(lead["telefone"])
    for chave in r.keys(f"{NAO_CONTATAR_PREFIX}*"):   # bloqueados de antes de um "Zerar banco"
        tel = chave[len(NAO_CONTATAR_PREFIX):]
        if tel not in vistos:
            itens.append({"telefone": tel, "status": "nao_quero", "historico": [], "origem": {}})
    return itens


def funil_html() -> str:
    itens = listar_funil()
    cont = {k: 0 for k in FUNIL_STATUS}
    for f in itens:
        cont[f.get("status", "pendente")] = cont.get(f.get("status", "pendente"), 0) + 1
    stats = "".join(f'<div class="stat"><div class="num">{cont[k]}</div><div class="label">{rot}</div></div>'
                    for k, (rot, _) in FUNIL_STATUS.items())
    # so quem ja passou da isca aparece na lista (pendentes e abordados ja estao nas listas abaixo)
    ativos = [f for f in itens if f.get("status") in ("respondeu", "testando", "pagou", "nao_quero")]
    ativos.sort(key=lambda f: (f.get("historico") or [{}])[-1].get("em", ""), reverse=True)
    linhas = ""
    for f in ativos[:200]:
        tel = esc(f.get("telefone", ""))
        st = f.get("status", "pendente")
        rot, cls = FUNIL_STATUS.get(st, (st, ""))
        ult = (f.get("historico") or [{}])[-1].get("em", "")[:16].replace("T", " ")
        primeiro = next((h.get("em", "") for h in f.get("historico", []) if h.get("status") == "enviado"), "")
        origem = (f.get("origem") or {}).get("fonte", "")
        info = " · ".join(x for x in (f"desde {ult}" if ult else "",
                                      f"1º contato {primeiro[:10]}" if primeiro else "",
                                      f"origem: {origem}" if origem else "") if x)
        botoes = "".join(
            f'<form method="post" action="/admin/leads/status/{tel}"><input type="hidden" name="status" value="{k}">'
            f'<button type="submit" class="btn">{FUNIL_STATUS[k][0]}</button></form>'
            for k in ("testando", "pagou") if k != st)
        if st == "nao_quero":
            botoes = (f'<form method="post" action="/admin/leads/desbloquear/{tel}" '
                      f'onsubmit="return confirm(\'Desbloquear? O sistema volta a poder mandar mensagem.\')">'
                      f'<button type="submit" class="btn">Desbloquear</button></form>')
        else:
            botoes += (f'<form method="post" action="/admin/leads/status/{tel}" '
                       f'onsubmit="return confirm(\'Marcar como não quero? O número não recebe mais mensagens.\')">'
                       f'<input type="hidden" name="status" value="nao_quero">'
                       f'<button type="submit" class="btn btn-danger">Não quero</button></form>')
        linhas += f"""
        <div class="aluno-row">
            <div>
                <div><strong>{esc(f.get("nome") or "(sem nome)")}</strong> <span class="badge badge-freemium">{tel}</span> <span class="badge {cls}">{rot}</span></div>
                <div class="aluno-info">{esc(info)}</div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap"><a href="/admin/leads/editar/{tel}" class="btn">Editar</a>{botoes}</div>
        </div>"""
    if not linhas:
        linhas = "<p style='color:#888;padding:12px 0'>Ninguem respondeu ainda.</p>"
    return f"""
    <div class="card">
        <h2>Funil</h2>
        <div class="stats">{stats}</div>
        <p style="font-size:13px;color:#888;margin:10px 0 8px;">Quem responde "não quero", "não, obrigado", "pare", "sair", "me tira da lista" e parecidos é bloqueado na hora e nunca mais recebe mensagem do sistema. No meio da demonstração, "não, obrigado" e "não quero" podem ser fala de paciente: não bloqueiam, só param os lembretes. "Testando" e "Pagou" são marcados aqui.</p>
        {linhas}
    </div>"""


# ============================================================
# AGRUPAR MENSAGENS SEGUIDAS (espera alguns segundos e responde uma vez so)
# ============================================================
DEBOUNCE_SEGUNDOS = float(os.environ.get("DEBOUNCE_SEGUNDOS", "12"))
FILA_PREFIX       = "fila:"
FILA_SEQ_PREFIX   = "fila_seq:"
_locks_conversa: dict = {}
_tarefas_ativas: set = set()


def _lock_conversa(telefone: str) -> asyncio.Lock:
    if telefone not in _locks_conversa:
        _locks_conversa[telefone] = asyncio.Lock()
    return _locks_conversa[telefone]


def agendar_resposta(telefone: str, texto: str):
    """Poe a mensagem na fila e agenda a resposta. Se chegar outra antes do prazo,
    o prazo recomeca e as mensagens sao juntadas numa resposta so."""
    r.rpush(f"{FILA_PREFIX}{telefone}", texto)
    r.expire(f"{FILA_PREFIX}{telefone}", 3600)
    r.set(f"fila_t:{telefone}", datetime.now().isoformat(), nx=True, ex=3600)   # hora da 1a mensagem do grupo
    seq = r.incr(f"{FILA_SEQ_PREFIX}{telefone}")
    r.expire(f"{FILA_SEQ_PREFIX}{telefone}", 3600)
    tarefa = asyncio.create_task(_responder_apos_espera(telefone, int(seq)))
    _tarefas_ativas.add(tarefa)
    tarefa.add_done_callback(_tarefas_ativas.discard)


async def _responder_apos_espera(telefone: str, seq: int):
    try:
        await asyncio.sleep(DEBOUNCE_SEGUNDOS)
        if int(r.get(f"{FILA_SEQ_PREFIX}{telefone}") or 0) != seq:
            return  # chegou mensagem mais nova: ela cuida da resposta
        async with _lock_conversa(telefone):
            pipe = r.pipeline()
            pipe.lrange(f"{FILA_PREFIX}{telefone}", 0, -1)
            pipe.delete(f"{FILA_PREFIX}{telefone}")
            pipe.get(f"fila_t:{telefone}")
            pipe.delete(f"fila_t:{telefone}")
            _res = pipe.execute()
            mensagens = _res[0]
            if not mensagens:
                return
            try:
                chegada = datetime.fromisoformat(_res[2])
            except Exception:
                chegada = datetime.now()
            texto = "\n".join(mensagens)
            if len(mensagens) > 1:
                print(f"AGRUPADAS {len(mensagens)} mensagens de {telefone}")
            import dono as DONO       # dono de clinica ativa: resposta das 7 confirmacoes, de duvida ou mudanca de ficha
            if await DONO.mensagem_no_numero_da_aga(telefone, texto):
                return
            if em_humano(telefone):
                # a equipe assumiu: so guarda a mensagem para aparecer no painel
                print(f"COM A EQUIPE {telefone}: assistente nao responde")
                if eh_prospect(telefone) and not esta_bloqueado(telefone) and pediu_para_sair(telefone, texto):
                    _virar_usuario(telefone)
                    bloquear_contato(telefone, texto)
                salvar_mensagem(telefone, "user", texto)
                return
            if eh_prospect(telefone) and not esta_bloqueado(telefone) and pediu_para_sair(telefone, texto):
                print(f"NAO QUERO de {telefone}: bloqueado")
                _virar_usuario(telefone)
                bloquear_contato(telefone, texto)
                salvar_mensagem(telefone, "user", texto)
                salvar_mensagem(telefone, "assistant", MSG_NAO_QUERO)
                await enviar_whatsapp(telefone, MSG_NAO_QUERO)
                return
            marcar_lead_falou(telefone, texto)
            msgs_fluxo = fluxo_resposta(telefone, texto, chegada)
            if msgs_fluxo is not None:
                resposta = SEP_MSG.join(msgs_fluxo)
            else:
                resposta = await chamar_claude(telefone, texto)
            for i, parte in enumerate(p for p in resposta.split(SEP_MSG) if p.strip()):
                if em_humano(telefone):
                    print(f"COM A EQUIPE {telefone}: resposta do assistente nao enviada")
                    break      # a equipe assumiu enquanto o assistente pensava
                if i:
                    await asyncio.sleep(2)
                await enviar_whatsapp(telefone, parte)
    except Exception as e:
        print(f"ERRO ao responder {telefone}: {e}")


async def _verificar_toques():
    if not horario_comercial() or EI.pausa():
        return
    for chave in r.keys(f"{FLOW_PREFIX}*"):
        tel = chave[len(FLOW_PREFIX):]
        try:
            fl = json.loads(r.get(chave) or "{}")
            if fl.get("fase") != "isca":
                continue
            decorrido = (datetime.now() - datetime.fromisoformat(fl["enviado_em"])).total_seconds()
            if decorrido < TOQUE_HORAS * 3600 or not lead_aberto(tel):
                continue
            async with _lock_conversa(tel):
                fl = json.loads(r.get(chave) or "{}")
                if fl.get("fase") != "isca" or esta_bloqueado(tel) or em_humano(tel):
                    continue
                if not EI.pegar_vez():
                    return                      # intervalo entre envios: o proximo fica para outra rodada
                fl["fase"] = "toque24"          # marca antes de enviar: nunca duplica
                salvar_flow(chave, fl)
                print(f"TOQUE 24h para {tel}")
                for i, m in enumerate(msgs_toque(fl)):
                    if i:
                        await asyncio.sleep(2)
                    await enviar_whatsapp(tel, m)
        except Exception as e:
            print(f"ERRO toque {tel}: {e}")


# ------------------------------------------------------------
# Retomada e nutricao do lead (Parte 1 e Parte 2 do Francisco): depois que o lead respondeu e parou,
# uma retomada de onde parou, D+3 e D+7 (contados da ultima mensagem dele) e, no fim, o audio do CEO
# (roteiro em revisao: por enquanto a equipe recebe o aviso para mandar).
# Sempre em horario comercial e no maximo uma por dia. Quem responde volta para o comeco.
# ------------------------------------------------------------
NUTRICAO_D3 = "A demonstração continua aqui.\n\nQuer mandar uma pergunta de paciente pra ver?"
NUTRICAO_D7_FIM = "Se quiser sair na frente, responde SIM que a gente assume.\n\nPra não receber mais, responde SAIR."


def marcar_lead_falou(telefone: str, texto: str = ""):
    chave, fl = obter_flow(telefone)
    if fl and fl.get("fase") in ("demo", "fim", "extras", "isca", "toque24"):
        fl["ultima_lead"] = datetime.now().isoformat()
        fl["nutricao"] = 0
        fl.pop("nutricao_em", None)
        fl["sem_lembrete"] = eh_nao_quero(texto)   # recusou no meio da conversa: sem lembrete, ate voltar a falar
        salvar_flow(chave, fl)


def media_resposta_cidade(cidade: str) -> int | None:
    """Minutos medios da primeira resposta dos leads da mesma cidade (precisa de pelo menos 3)."""
    if not cidade:
        return None
    tempos = []
    for k in r.scan_iter(f"{DEMORA_PREFIX}*", count=500):
        tel = k[len(DEMORA_PREFIX):]
        if _sem_acento(obter_lead_info(tel).get("cidade", "")).strip() == _sem_acento(cidade).strip():
            try:
                tempos.append(int(r.get(k) or 0))
            except ValueError:
                pass
    return round(sum(tempos) / len(tempos) / 60) if len(tempos) >= 3 else None


def msg_retomada_lead(fl: dict) -> str:
    if fl.get("fase") == "fim":
        return "Ficou alguma dúvida sobre como funciona? Pode perguntar o que quiser."
    if fl.get("continuar_enviado"):
        return "Se quiser, me manda outra pergunta de paciente. Ou, se preferir, te conto em duas mensagens como funciona."
    return "A demonstração ficou no meio, e a Clínica AGA está esperando a sua resposta. Quer continuar de onde parou?"


def msg_d7(telefone: str) -> str:
    cidade = obter_lead_info(telefone).get("cidade", "")
    z = media_resposta_cidade(cidade)
    if z:
        _, fl = obter_flow(telefone)
        quem = _tp(fl)["nome"]
        return (f"Último toque: nas conversas com {quem} de {cidade}, a primeira resposta levou em média {z} minutos.\n\n"
                + NUTRICAO_D7_FIM)
    return "Último toque. " + NUTRICAO_D7_FIM


def proxima_nutricao(telefone: str, fl: dict, agora: datetime) -> tuple[int, str] | None:
    """(nova etapa, mensagem) ou None. Etapa 4 = audio do CEO (aviso para a equipe)."""
    if fl.get("fase") not in ("demo", "fim") or not fl.get("ultima_lead") or fl.get("sem_lembrete"):
        return None
    if fl.get("nutricao_em", "")[:10] == agora.date().isoformat():
        return None                                # no maximo uma por dia
    dias = (agora - datetime.fromisoformat(fl["ultima_lead"])).total_seconds() / 86400
    etapa = int(fl.get("nutricao", 0))
    espera_1 = 2 if fl.get("fase") == "fim" else 1
    if etapa == 0 and dias >= espera_1:
        return 1, msg_retomada_lead(fl)
    if etapa == 1 and dias >= 3:
        return 2, NUTRICAO_D3
    if etapa == 2 and dias >= 7:
        return 3, msg_d7(telefone)
    if etapa == 3 and dias >= 8:
        return 4, ""
    return None


async def _verificar_nutricao():
    if not horario_comercial() or EI.pausa():
        return
    agora = datetime.now()
    for chave in r.keys(f"{FLOW_PREFIX}*"):
        tel = chave[len(FLOW_PREFIX):]
        try:
            fl = json.loads(r.get(chave) or "{}")
            prox = proxima_nutricao(tel, fl, agora)
            if not prox or not lead_aberto(tel):
                continue
            async with _lock_conversa(tel):
                fl = json.loads(r.get(chave) or "{}")
                prox = proxima_nutricao(tel, fl, agora)
                f = obter_funil(tel) or {}
                if not prox or esta_bloqueado(tel) or em_humano(tel) or f.get("status") in ("pagou", "nao_quero"):
                    continue
                etapa, msg = prox
                if msg and not EI.pegar_vez():
                    return                      # intervalo entre envios
                fl["nutricao"] = etapa
                fl["nutricao_em"] = agora.isoformat()
                salvar_flow(chave, fl)          # marca antes de enviar: nunca duplica
                if msg:
                    salvar_mensagem(tel, "assistant", msg)
                    await enviar_whatsapp(tel, msg)
                else:
                    await _avisar_equipe(f"Lead {tel} terminou a nutrição sem responder: hora do áudio do CEO.",
                                         "Áudio do CEO")
        except Exception as e:
            print(f"ERRO nutricao {tel}: {e}")


async def _loop_toques():
    while True:
        await asyncio.sleep(60)
        try:
            await _verificar_toques()
            await _verificar_nutricao()
            await _enviar_proxima_isca()
        except Exception as e:
            print(f"ERRO loop toques: {e}")


async def _avisar_equipe(texto: str, assunto: str):
    from clinicas import avisar_equipe_aga
    await avisar_equipe_aga(texto, assunto)


async def _loop_conexao_whatsapp():
    """De tempos em tempos pergunta a cada provedor se o numero esta conectado (medicao do teste)."""
    try:
        minutos = max(1, int(os.environ.get("WHATSAPP_CHECAGEM_MIN", "5")))
    except ValueError:
        minutos = 5
    while True:
        try:
            await WA.checar_todos(avisar=_avisar_equipe)
        except Exception as e:
            print(f"ERRO checagem whatsapp: {e}")
        await asyncio.sleep(minutos * 60)


@app.on_event("startup")
async def _iniciar_rotinas():
    from rotinas import loop as _loop_rotinas_clinicas      # resumo de sabado, segunda e retomadas
    for rotina in (_loop_toques, _loop_conexao_whatsapp, _loop_rotinas_clinicas):
        tarefa = asyncio.create_task(rotina())
        _tarefas_ativas.add(tarefa)
        tarefa.add_done_callback(_tarefas_ativas.discard)


# ============================================================
# PAINEL: conexao do WhatsApp (teste Z-API x Evolution)
# ============================================================

def _hora_sp(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso).astimezone(WA.TZ_SP).strftime("%d/%m %H:%M")
    except Exception:
        return iso


@app.get("/admin/whatsapp", response_class=HTMLResponse)
def painel_whatsapp(admin: str = Depends(verificar_admin), msg: str = "", dias: int = 21):
    ativo = WA.provedor()
    nomes = {"zapi": "Z-API", "evolution": "Evolution"}
    cards = ""
    configurados = WA.provedores_configurados()
    for via in ("zapi", "evolution"):
        if via not in configurados:
            falta = "ZAPI_INSTANCE_ID e ZAPI_TOKEN" if via == "zapi" else "EVOLUTION_URL, EVOLUTION_API_KEY e EVOLUTION_INSTANCE"
            cards += f"""<div class="card"><h2>{nomes[via]}</h2>
                <p style="color:#888">Não configurada. Falta no Railway: {falta}.</p></div>"""
            continue
        rs = WA.resumo(via, dias)
        est = rs.get("estado") or {}
        estado = est.get("estado", "ainda não checado")
        cor = "badge-ativo" if estado == WA.ESTADO_OK else "badge-inativo"
        papel = "responde as mensagens" if via == ativo else "só medindo"
        disp = "—" if rs.get("disponibilidade") is None else f"{rs['disponibilidade']}%"
        linhas = "".join(
            f"<div class='aluno-row'><div>{_hora_sp(q.get('inicio'))} até {_hora_sp(q.get('fim'))}</div>"
            f"<div>{q.get('minutos', 0)} min · {esc(q.get('motivo', ''))}</div></div>"
            for q in rs.get("lista_quedas", [])) or "<p style='color:#888'>Nenhuma queda no período.</p>"
        aberta = rs.get("queda_aberta")
        aviso = (f"<p class='success' style='background:#fee2e2;color:#dc2626'>Fora do ar desde "
                 f"{_hora_sp(aberta['inicio'])}.</p>") if aberta else ""
        cards += f"""
        <div class="card">
            <h2>{nomes[via]} <span class="badge {cor}">{esc(estado)}</span>
                <span class="badge badge-freemium">{papel}</span></h2>
            {aviso}
            <div class="stats">
                <div class="stat"><div class="num">{disp}</div><div class="label">no ar</div></div>
                <div class="stat"><div class="num">{rs.get('quedas', 0)}</div><div class="label">quedas</div></div>
                <div class="stat"><div class="num">{rs.get('minutos_fora', 0)}</div><div class="label">minutos fora</div></div>
                <div class="stat"><div class="num">{rs.get('maior_queda_min', 0)}</div><div class="label">maior queda (min)</div></div>
                <div class="stat"><div class="num">{rs.get('envios_ok', 0)}</div><div class="label">envios ok</div></div>
                <div class="stat"><div class="num">{rs.get('envios_falha', 0)}</div><div class="label">envios com falha</div></div>
                <div class="stat"><div class="num">{rs.get('recebidas', 0)}</div><div class="label">mensagens recebidas</div></div>
            </div>
            <p class="total" style="margin-top:12px">Medindo desde {_hora_sp(rs.get('monitorando_desde'))} ·
                última checagem {_hora_sp(rs.get('ultima_checagem'))} · últimos {dias} dias</p>
            <h2 style="margin-top:12px">Quedas</h2>
            {linhas}
            <form method="post" action="/admin/whatsapp/zerar/{via}" style="margin-top:12px"
                  onsubmit="return confirm('Zerar a medição da {nomes[via]}? Quedas, eventos e contagens dela recomeçam do zero.')">
                <button class="btn btn-warning">Zerar medição da {nomes[via]}</button>
            </form>
        </div>"""
    eventos = "".join(
        f"<div class='aluno-row'><div>{_hora_sp(e.get('quando'))} · {nomes.get(e.get('via'), e.get('via'))}</div>"
        f"<div>{esc(e.get('estado', ''))} <span style='color:#aaa'>({esc(e.get('origem', ''))})</span></div></div>"
        for e in WA.ultimos_eventos(40)) or "<p style='color:#888'>Nada ainda.</p>"
    opcoes = "".join(f'<option value="{v}" {"selected" if v == ativo else ""}>{nomes[v]}</option>' for v in configurados)
    aviso_msg = f'<div class="success">{esc(msg)}</div>' if msg else ""
    conteudo = f"""
    {aviso_msg}
    <div class="card">
        <h2>Quem responde agora: {nomes[ativo]}</h2>
        <p style="font-size:14px;color:#555">Para trocar, mude WHATSAPP_PROVEDOR no Railway (zapi ou evolution).
        As clínicas não mudam: cada uma segue na sua instância da Z-API.</p>
    </div>
    {cards}
    {'<div class="card"><h2>Conectar o número na Evolution</h2><a class="btn btn-primary" href="/admin/whatsapp/conectar">Mostrar o QR Code</a></div>' if "evolution" in configurados else ''}
    <div class="card">
        <h2>Mandar uma mensagem de teste</h2>
        <form method="post" action="/admin/whatsapp/teste" style="display:flex;gap:8px;flex-wrap:wrap">
            <input type="text" name="telefone" placeholder="Seu número, ex. 51 99999-8888" style="flex:1;min-width:200px" required>
            <select name="via" style="padding:10px;border-radius:8px;border:1px solid #ddd">{opcoes}</select>
            <button class="btn btn-primary">Enviar</button>
        </form>
    </div>
    <div class="card"><h2>Últimas mudanças de conexão</h2>{eventos}</div>
    """
    return base_html("WhatsApp", conteudo, "whatsapp")


@app.get("/admin/whatsapp/qr")
async def whatsapp_qr_json(admin: str = Depends(verificar_admin)):
    return await WA.qr_evolution()


@app.get("/admin/whatsapp/conectar", response_class=HTMLResponse)
def whatsapp_conectar(admin: str = Depends(verificar_admin)):
    conteudo = """
    <div class="card" style="text-align:center">
        <h2>Conectar o WhatsApp na Evolution</h2>
        <p style="font-size:14px;color:#555">Abra esta página no computador. No celular: WhatsApp → Aparelhos conectados →
        Conectar um aparelho → aponte para o QR Code. Ele se renova sozinho.</p>
        <img id="qr" alt="" style="width:300px;height:300px;margin:16px auto;display:block">
        <p id="st">Gerando o QR Code…</p>
    </div>
    <script>
    async function tick() {
        try {
            const d = await (await fetch('/admin/whatsapp/qr')).json();
            const qr = document.getElementById('qr'), st = document.getElementById('st');
            if (d.conectado) { qr.style.display = 'none'; st.innerHTML = '<b>Conectado!</b> Pode fechar esta página.'; return; }
            if (d.erro) { st.textContent = 'Erro: ' + d.erro; }
            else { if (d.qr) qr.src = d.qr; st.textContent = 'Aguardando a leitura (' + d.estado + ')…'; }
        } catch (e) { document.getElementById('st').textContent = 'Erro: ' + e; }
        setTimeout(tick, 20000);
    }
    tick();
    </script>"""
    return base_html("Conectar WhatsApp", conteudo, "whatsapp")


@app.post("/admin/whatsapp/zerar/{via}")
def whatsapp_zerar(via: str, admin: str = Depends(verificar_admin)):
    if via not in ("zapi", "evolution"):
        raise HTTPException(status_code=404)
    WA.zerar(via)
    return RedirectResponse(url=f"/admin/whatsapp?msg={quote('Medição zerada. Recomeça a contar a partir de agora.')}",
                            status_code=303)


@app.post("/admin/whatsapp/teste")
async def whatsapp_teste(telefone: str = Form(...), via: str = Form("zapi"), admin: str = Depends(verificar_admin)):
    via = "evolution" if via == "evolution" else "zapi"
    quando = agora_brasilia().strftime("%d/%m %H:%M")
    ok = await WA.enviar_texto(telefone, f"Mensagem de teste do painel ({via}, {quando}).", via=via)
    texto = "Enviada. Confira no celular." if ok else "Não foi. Veja o estado da conexão abaixo."
    return RedirectResponse(url=f"/admin/whatsapp?msg={quote(texto)}", status_code=303)


# ============================================================
# WEBHOOK do WhatsApp (Z-API e Evolution chegam aqui)
# ============================================================

@app.post("/webhook")
async def webhook(request: Request):
    recebida = None
    try:
        dados = await request.json()

        via = "zapi"
        if WA.eh_evolution(dados):
            via = "evolution"
            token = os.environ.get("EVOLUTION_WEBHOOK_TOKEN", "")
            if token and not secrets.compare_digest(request.query_params.get("token", ""), token):
                return {"status": "ignorado"}
            if WA.de_outra_instancia(dados):
                return {"status": "outra_instancia"}
            WA.registrar_webhook_evolution(dados)
            # so baixa audio/arquivo se for este provedor que responde
            dados = await WA.evolution_para_zapi(dados, com_midia=(WA.provedor() == "evolution"))
            if dados is None:
                return {"status": "ok"}

        if dados.get("type") != "ReceivedCallback":
            return {"status": "ignorado"}
        if dados.get("isGroup"):
            return {"status": "ignorado"}
        if dados.get("fromMe"):
            # conversa assumida pela equipe: o que ela escreve pelo celular entra no historico
            _tel, _txt = dados.get("phone", ""), (dados.get("text") or {}).get("message", "")
            if _tel and _txt and via == WA.provedor() and em_humano(_tel):
                salvar_mensagem(_tel, "assistant", _txt)
            return {"status": "ignorado"}

        telefone = dados.get("phone", "")
        if not telefone:
            return {"status": "ignorado"}

        WA.contar_recebida(via)
        if via != WA.provedor():
            # o mesmo numero ligado nos dois provedores: o outro so conta, para comparar; nao responde duas vezes
            return {"status": "so_medicao"}
        if WA.recebida_repetida(dados, "vendas"):
            return {"status": "repetida"}
        recebida = dados

        texto_midia = await processar_midia(dados)
        if texto_midia:
            agendar_resposta(telefone, texto_midia)
            return {"status": "ok"}

        texto = dados.get("text", {}).get("message", "")
        if not texto:
            return {"status": "ignorado"}

        print(f"MSG de {telefone}: {len(texto)} letras")
        agendar_resposta(telefone, texto)
        return {"status": "ok"}

    except Exception as e:
        print(f"ERRO webhook: {e}")
        if recebida:
            WA.esquecer_recebida(recebida, "vendas")
        return {"status": "erro", "detalhe": str(e)}
