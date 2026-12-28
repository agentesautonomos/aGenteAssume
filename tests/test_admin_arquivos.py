"""Painel admin: ver e baixar o prompt principal e os arquivos de nicho."""
import base64
import importlib
import os
import sys

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.setenv("ADMIN_USER", "adm")
    monkeypatch.setenv("ADMIN_PASS", "senha")
    falso = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: falso)
    import main
    main = importlib.reload(main)
    return main, TestClient(main.app, headers={"Authorization": "Basic " + base64.b64encode(b"adm:senha").decode()})


def test_baixar_prompt_antigo(cli):
    main, c = cli
    main.r.set(main.PROMPT_KEY, "Você é o assistente <a gente assume> & cia.")
    r = c.get("/admin/prompt/baixar")
    assert r.status_code == 200
    assert r.text == "Você é o assistente <a gente assume> & cia."
    assert "prompt_antigo.txt" in r.headers["content-disposition"]


def test_tela_do_prompt_escapa_o_texto(cli):
    main, c = cli
    main.r.set(main.PROMPT_KEY, "antes </textarea> depois")
    html = c.get("/admin/prompt").text
    assert "antes &lt;/textarea&gt; depois" in html
    assert "/admin/prompt/baixar" in html
    assert "fora de uso" in html and "Salvar" not in html
    assert c.post("/admin/prompt", data={"prompt": "novo"}).status_code == 405      # nao da mais para editar
    assert main.prompt_antigo() == "antes </textarea> depois"


def test_ver_e_baixar_arquivo_de_nicho(cli):
    main, c = cli
    main.salvar_arquivo("nicho_dentista", "Script do dentista")
    main.salvar_arquivo("tabela", "Tabela")
    lista = c.get("/admin/arquivos").text
    assert "/admin/arquivos/ver/tabela" in lista
    assert "/admin/arquivos/ver/nicho_dentista" not in lista   # roteiro de nicho fica em /admin/nichos
    r = c.get("/admin/arquivos/ver/nicho_dentista")
    assert r.status_code == 200 and r.text == "Script do dentista"
    assert "content-disposition" not in r.headers
    r = c.get("/admin/arquivos/ver/nicho_dentista?baixar=1")
    assert "nicho_dentista.txt" in r.headers["content-disposition"]


def test_arquivo_inexistente_e_sem_senha(cli):
    main, c = cli
    assert c.get("/admin/arquivos/ver/nao_existe").status_code == 404
    assert TestClient(main.app).get("/admin/prompt/baixar").status_code == 401


def test_upload_de_nicho_e_ignorado_e_arquivo_solto_nao_vale(cli):
    main, c = cli
    r = c.post("/admin/arquivos", files=[("arquivos", ("nicho_advogados.txt", b"Script", "text/plain"))],
               follow_redirects=False)
    from urllib.parse import unquote
    assert "de nicho ignorado" in unquote(r.headers["location"])
    assert main.obter_arquivo("nicho_advogados") is None
    main.salvar_arquivo("nicho_dentista", "Roteiro antigo")      # solto, sem nicho cadastrado
    main.salvar_arquivo("nicho_dentistas", "Roteiro novo")       # Parte 2 do nicho padrao
    assert list(main.listar_nichos_disponiveis()) == ["nicho_dentistas"]


def test_leads_sem_campos_de_isca_e_venda(cli):
    main, c = cli
    main.r.set("config:isca_texto", "texto velho")
    main.r.set("config:pitch_conversao", "pitch velho")
    assert main.obter_oi_texto() == main.OI_TEXTO_PADRAO
    assert main.obter_pitch() == main.PITCH_PADRAO
    html = c.get("/admin/leads").text
    assert "Mensagem da isca" not in html and "/admin/leads/pitch" not in html
    assert c.post("/admin/leads/pitch", data={"pitch": "x"}).status_code in (404, 405)
