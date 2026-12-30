"""A página Assinaturas mostra as clínicas que pagaram, e não só o sistema antigo por telefone."""
from fastapi.testclient import TestClient

import clinicas as CL
from test_whatsapp_provedor import ADMIN, http_falso, m, wa  # noqa: F401


def test_clinica_que_pagou_aparece(m, monkeypatch):  # noqa: F811
    from datetime import timedelta
    em = CL.agora().isoformat(timespec="seconds")
    ate = CL.agora() + timedelta(days=30)
    lista = [{"slug": "letti", "nome": "Dentística <Letti>", "situacao": "ativa", "pago_ate": ate.isoformat(),
              "pagamentos": [{"id": "1", "valor": 89, "metodo": "bank_transfer", "em": em}]},
             {"slug": "sem", "nome": "Nunca pagou", "situacao": "pendente"}]
    monkeypatch.setattr(CL, "listar_clinicas", lambda: lista)
    html = TestClient(m.app).get("/admin/assinaturas", auth=ADMIN).text
    assert "Dentística &lt;Letti&gt;" in html and "/admin/clinicas/letti" in html
    assert f"Ativa até {ate.strftime('%d/%m/%Y')}" in html and "Nunca pagou" not in html
