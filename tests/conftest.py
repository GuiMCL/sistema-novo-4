"""Setup dos testes: banco SQLite em diretório temporário + limpeza por teste.

As variáveis de ambiente precisam ser setadas ANTES de qualquer import do
pacote `app` (o engine e o init_db rodam na importação). O `autouse` limpa as
tabelas e desliga o aviso ao dono (sem chamada de rede nos testes).
"""

import os
import tempfile
from datetime import date, timedelta

_tmp = tempfile.mkdtemp(prefix="mcp_test_")
os.environ["MCP_DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ.setdefault("MCP_TZ", "America/Sao_Paulo")
os.environ.setdefault("ADMIN_PASS", "teste")
os.environ.setdefault("OWNER_PHONE", "5545999990000")

import pytest
from sqlmodel import select

from app import auth, db

# Populado na primeira execução de `banco_limpo` e restaurado após cada teste.
_HORARIOS_INICIAIS = None

TEL_CLIENTE = "5545999990001"
JID_CLIENTE = f"{TEL_CLIENTE}@s.whatsapp.net"

# Uma data futura em dia útil: amanhã pode cair no fim de semana/feriado.
_dia_teste = date.today() + timedelta(days=1)
while _dia_teste.weekday() >= 5 or db.feriado_nacional(_dia_teste):
    _dia_teste += timedelta(days=1)
DATA_TESTE_FUTURA = _dia_teste.isoformat()


@pytest.fixture
def data_futura():
    """Próximo dia útil para testes que precisam de data válida."""
    return DATA_TESTE_FUTURA


@pytest.fixture(autouse=True)
def banco_limpo():
    """Limpa as tabelas entre testes e devolve os horários ao estado original.

    HorarioFuncionamento ficou de fora da limpeza de propósito (é configuração,
    não dado de teste) — mas aí qualquer teste que chame `substituir_horarios`
    vazava expediente para os próximos e quebrava `test_expediente.py`. O
    estado inicial é capturado uma vez e restaurado após cada teste.
    """
    global _HORARIOS_INICIAIS
    if _HORARIOS_INICIAIS is None:
        _HORARIOS_INICIAIS = [(h.dia_semana, h.inicio, h.fim) for h in db.listar_horarios()]

    with db._lock, db._session() as s:
        for t in (db.Agendamento, db.Bloqueio, db.Tarefa, db.Servico, db.Vaga, db.Cliente, db.Conversa):
            for o in s.exec(select(t)).all():
                s.delete(o)
        s.commit()
    db.update_config(avisar_dono=False)
    yield
    db.substituir_horarios(_HORARIOS_INICIAIS)


@pytest.fixture
def cliente():
    """Remetente = cliente (não-dono) no contextvar, como faz o pipeline."""
    token = auth.solicitante_ctx.set(JID_CLIENTE)
    try:
        yield TEL_CLIENTE
    finally:
        auth.solicitante_ctx.reset(token)


@pytest.fixture
def dono():
    token = auth.solicitante_ctx.set("5545999990000@s.whatsapp.net")
    try:
        yield "5545999990000"
    finally:
        auth.solicitante_ctx.reset(token)


def criar_servico(nome="Troca do condensador", duracao=60):
    return db.criar_servico(nome=nome, descricao=nome, valor=100.0, duracao_min=duracao)


def criar_vaga(nome="Box 1"):
    return db.criar_vaga(nome=nome)

@pytest.fixture
def painel():
    """Cliente do /atendimento com o admin autenticado."""
    from fastapi.testclient import TestClient

    from app import atendimento as at_mod
    from app.main import app as fastapi_app

    fastapi_app.dependency_overrides[at_mod.auth.login_required] = lambda: db.Usuario(
        nome="Atendente", email="a@a", papel="admin"
    )
    yield TestClient(fastapi_app, raise_server_exceptions=False)
    fastapi_app.dependency_overrides.clear()
