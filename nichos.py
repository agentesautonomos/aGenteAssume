"""
Prompt em 3 partes e cadastro de nichos (handoff do Francisco, 11/12/2026).

    Parte 1  Tom e diretriz geral      um texto global, igual para todos os nichos
    Parte 2  Fluxo de prospecção       por nicho (vale para o número de vendas)
    Parte 3  Manual do atendimento     por nicho (atendimento das clínicas e número de vendas)
    Parte 3  Demonstração              por nicho (ficha do negócio fictício; SÓ o número de vendas)

Atendimento de um cliente  = Parte 1 + Parte 3 Manual do nicho dele + ficha do negócio (clinicas.montar_prompt).
Prospecção de um lead      = Parte 1 + Parte 2 + Parte 3 Manual e Demonstração do nicho do lead (main.montar_prompt_vendas).

Enquanto uma parte estiver vazia, o produto usa o texto que já existia (as regras escritas em
clinicas.montar_prompt e o prompt principal de /admin/prompt). Assim nada muda até a equipe subir os textos.

Redis:
    cl:prompt:parte1     texto da Parte 1
    cl:nicho:{id}        json do nicho (campos em CAMPOS)
    cl:nichos            set com os ids
A Parte 2 de cada nicho também é gravada como arquivo de nicho (config:arquivo:nicho_{id}), que é o que a
prospecção já usa para classificar o lead e carregar o script. Sem duplicar lógica.
"""
import os
import re
import json
import unicodedata

import redis

R = redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379"), decode_responses=True)

NICHO_PADRAO = "dentistas"
CHAVE_PARTE1 = "cl:prompt:parte1"
ARQUIVO_PREFIX = "config:arquivo:"      # o mesmo de main.py

# campo: (rótulo no admin, exemplo de dentistas)
CAMPOS = {
    "nome": ("Nome do nicho, no plural", "dentistas"),
    "cliente": ("Como chamam quem compra", "paciente"),
    "ficticio": ("Negócio fictício da demonstração", "Clínica AGA"),
    "frase_resultado": ("Frase do resultado da semana ({n} vira o número)", "E {n} pacientes novos já estão na sua agenda."),
    "frase_proximo": ("Próximo passo do nicho", "consulta marcada"),
    "frase_fechamento": ("Fechamento do nicho", "E já deixa a consulta marcada."),
}
TEXTOS = ("parte2", "parte3", "parte3_demo", "perguntas_ativacao", "biblioteca", "isca", "perguntas_extras", "resposta_isca")
ASSINATURA = "A gente assume. Você só ganha."   # assinatura da marca (Parte 1): fecha o resumo semanal e a venda

# Textos da prospecção (Parte 2) que mudam por nicho. Sem eles, o nicho usa os de dentistas.
PROSPECCAO_DENTISTAS = {
    "isca": "Oi, boa tarde! Vocês fazem clareamento dental? Queria saber quanto custa e se tem vaga essa semana",
    "perguntas_extras": "Dói fazer o clareamento?\nVocês aceitam cartão parcelado?\nPrecisa fazer limpeza antes?",
    "resposta_isca": ("Oi, boa tarde! Fazemos sim, o clareamento dental é um dos nossos procedimentos mais procurados.\n\n"
                      "Pra eu te orientar direitinho, você já fez algum clareamento antes ou seria a primeira vez?"),
}

_PASTA_PADRAO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nichos_padrao")


def _arquivo_padrao(nome: str) -> str:
    """Textos que o PO entregou para dentistas (pasta nichos_padrao). Valem enquanto o campo do admin estiver vazio."""
    try:
        with open(os.path.join(_PASTA_PADRAO, nome), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


TEXTOS_PO_DENTISTAS = {"perguntas_ativacao": _arquivo_padrao("dentistas-perguntas-ativacao.txt"),
                       "biblioteca": _arquivo_padrao("dentistas-biblioteca.txt")}

PADRAO_DENTISTAS = {"id": NICHO_PADRAO, "nome": "dentistas", "cliente": "paciente", "ficticio": "Clínica AGA",
                    "frase_resultado": "E {n} pacientes novos já estão na sua agenda.",
                    "frase_proximo": "consulta marcada", "frase_fechamento": "E já deixa a consulta marcada.",
                    **PROSPECCAO_DENTISTAS}


def nicho_id(txt: str) -> str:
    t = unicodedata.normalize("NFKD", txt or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")[:40]


# Ajustes do PO aplicados na Parte 1 que já está salva (linha antiga -> linha nova). Roda uma vez por texto.
_AJUSTES_PARTE1 = [
    ("Tem fidelidade? | Não.",
     "Tem fidelidade ou taxa de instalação? | Não. Só a mensalidade de R$ 89, sem fidelidade e sem taxa de instalação."),
]


def obter_parte1() -> str:
    """Parte 1 salva no admin (a versão do PO fica em nichos_padrao/parte1.txt, para referência)."""
    v = R.get(CHAVE_PARTE1)
    if not v:
        return ""
    linhas = v.split("\n")
    novo = [next((b for a, b in _AJUSTES_PARTE1 if ln.strip() == a), ln) for ln in linhas]
    if novo != linhas:
        v = "\n".join(novo)
        R.set(CHAVE_PARTE1, v)
    return v


def salvar_parte1(texto: str):
    R.set(CHAVE_PARTE1, (texto or "").strip())


def obter_nicho(nid: str) -> dict | None:
    v = R.get(f"cl:nicho:{nid}")
    if v:
        n = json.loads(v)
    elif nid == NICHO_PADRAO:
        n = dict(PADRAO_DENTISTAS)
    else:
        return None
    if not (n.get("parte2") or "").strip():
        n["parte2"] = R.get(f"{ARQUIVO_PREFIX}nicho_{nid}") or ""   # script de prospeccao que ja existia
    if nid == NICHO_PADRAO:
        if n.get("frase_fechamento") == ASSINATURA:                 # campo antigo guardava a assinatura da marca
            n["frase_fechamento"] = PADRAO_DENTISTAS["frase_fechamento"]
        for k, v in PROSPECCAO_DENTISTAS.items():                   # nicho salvo antes destes campos
            if k not in n:
                n[k] = v
        for k, v in TEXTOS_PO_DENTISTAS.items():                    # arquivos do PO, se o admin ainda nao tem
            if not (n.get(k) or "").strip():
                n[k] = v
    return n


def textos_prospeccao(nid: str | None) -> dict:
    """isca, perguntas_extras (lista), resposta_isca, cliente, ficticio e nome do nicho; o que faltar vem de dentistas."""
    n = obter_nicho(nid or NICHO_PADRAO) or {}
    t = {k: (n.get(k) or "").strip() or v for k, v in PROSPECCAO_DENTISTAS.items()}
    t["perguntas_extras"] = [x.strip(" -•\t") for x in t["perguntas_extras"].splitlines() if x.strip(" -•\t")]
    for k in ("cliente", "ficticio", "nome"):
        t[k] = (n.get(k) or "").strip() or PADRAO_DENTISTAS[k]
    return t


def salvar_nicho(n: dict):
    nid = n["id"]
    R.set(f"cl:nicho:{nid}", json.dumps(n, ensure_ascii=False))
    R.sadd("cl:nichos", nid)
    if (n.get("parte2") or "").strip():       # vazio nao apaga o arquivo (isso se faz em /admin/arquivos)
        R.set(f"{ARQUIVO_PREFIX}nicho_{nid}", n["parte2"])


def apagar_nicho(nid: str):
    R.delete(f"cl:nicho:{nid}", f"{ARQUIVO_PREFIX}nicho_{nid}")
    R.srem("cl:nichos", nid)


def listar_nichos() -> list:
    ids = set(R.smembers("cl:nichos")) | {NICHO_PADRAO}
    return [n for n in (obter_nicho(i) for i in sorted(ids)) if n]


def nicho_da_clinica(c: dict) -> dict:
    return obter_nicho(c.get("nicho") or NICHO_PADRAO) or dict(PADRAO_DENTISTAS)


def nicho_do_arquivo(nome_arquivo: str | None) -> dict | None:
    """Nicho cadastrado cuja Parte 2 é o arquivo nicho_{id} (o nicho do lead na prospecção)."""
    if not nome_arquivo or not nome_arquivo.startswith("nicho_"):
        return None
    n = obter_nicho(nome_arquivo[len("nicho_"):])
    return n if n and R.sismember("cl:nichos", n["id"]) else None


def manual_do_atendimento(n: dict) -> str:
    """Parte 3 que vai para as clínicas de verdade: só o Manual, inteiro. A Demonstração (campo parte3_demo) nunca vai.
    Nicho que ainda tem as duas num arquivo só (sem parte3_demo): os capítulos da demonstração ficam de fora, senão
    os preços de exemplo chegam aos pacientes."""
    texto = (n.get("parte3") or "").strip()
    if (n.get("parte3_demo") or "").strip():
        return texto
    ficticio = n.get("ficticio") or ""
    marca = re.compile(r"demonstra[çc]" + (f"|{re.escape(ficticio)}" if ficticio else ""), re.I)
    fica, dentro = [], True
    for linha in texto.split("\n"):
        if linha.startswith("## "):
            dentro = not marca.search(linha)
        if dentro:
            fica.append(linha)
    return "\n".join(fica).strip()


_MARCADORES = ("negócio", "negocio", "NEGÓCIO", "NEGOCIO", "Negócio", "Negocio")


def preencher(texto: str, negocio: str) -> str:
    """Troca {negócio} pelo nome do negócio (o resto do texto vai como está)."""
    for m in _MARCADORES:
        texto = texto.replace("{" + m + "}", negocio)
    return texto
