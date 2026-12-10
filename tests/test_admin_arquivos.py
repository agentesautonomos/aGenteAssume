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


def test_baixar_prompt_principal(cli):
    main, c = cli
    main.salvar_prompt("Você é o assistente <a gente assume> & cia.")
    r = c.get("/admin/prompt/baixar")
    assert r.status_code == 200
    assert r.text == "Você é o assistente <a gente assume> & cia."
    assert "prompt_principal.txt" in r.headers["content-disposition"]


def test_tela_do_prompt_escapa_o_texto(cli):
    main, c = cli
    main.salvar_prompt("antes </textarea> depois")
    html = c.get("/admin/prompt").text
    assert "antes &lt;/textarea&gt; depois" in html
    assert "/admin/prompt/baixar" in html


def test_ver_e_baixar_arquivo_de_nicho(cli):
    main, c = cli
    main.salvar_arquivo("nicho_dentista", "Script do dentista")
    lista = c.get("/admin/arquivos").text
    assert "/admin/arquivos/ver/nicho_dentista" in lista
    r = c.get("/admin/arquivos/ver/nicho_dentista")
    assert r.status_code == 200 and r.text == "Script do dentista"
    assert "content-disposition" not in r.headers
    r = c.get("/admin/arquivos/ver/nicho_dentista?baixar=1")
    assert "nicho_dentista.txt" in r.headers["content-disposition"]


def test_arquivo_inexistente_e_sem_senha(cli):
    main, c = cli
    assert c.get("/admin/arquivos/ver/nao_existe").status_code == 404
    assert TestClient(main.app).get("/admin/prompt/baixar").status_code == 401
