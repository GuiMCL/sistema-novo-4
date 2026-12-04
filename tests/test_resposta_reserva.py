"""A mensagem de reserva deve corresponder à escrita real no banco."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart,
    UserPromptPart,
)

from app import agente, auth, db, tools
from tests.conftest import JID_CLIENTE, criar_vaga


@pytest.fixture(autouse=True)
def quinta(monkeypatch):
    monkeypatch.setattr(tools, "_agora_local", lambda: datetime(2026, 12, 3, 16))


def _retorno(nome, conteudo):
    return ModelRequest(parts=[ToolReturnPart(tool_name=nome, content=conteudo)])


def _reserva(nome="Miguel", dia="2026-12-07"):
    return tools.agendar(nome_cliente=nome, data=dia, servico_nome="Revisão do Ecosport")


@pytest.mark.parametrize("texto", [
    "Só confirmando: ficou para *07/12/2026*, correto?",
    "Seu agendamento está confirmado para 07/12/2026.",
    "Reservei para 07/12/2026.",
    "Seu atendimento ficou agendado para 07/12/2026.",
    "Seu atendimento está *reservado* para 07/12/2026.",
])
def test_nao_confirma_sem_reserva(cliente, texto):
    resposta = agente._validar_resposta_agendamento(texto, JID_CLIENTE, [])
    assert "ainda não foi realizado" in resposta
    assert db.listar_agendamentos() == []


def test_dia_lotado_oferece_proxima_data_mesmo_se_modelo_confirmar(cliente):
    criar_vaga()
    token = auth.solicitante_ctx.set("5545999990002")
    try:
        assert _reserva("Outro")["ok"]
    finally:
        auth.solicitante_ctx.reset(token)
    erro = _reserva()
    assert "erro" in erro
    resposta = agente._validar_resposta_agendamento(
        "Perfeito, ficou para 07/12/2026.", JID_CLIENTE, [_retorno("agendar", erro)]
    )
    assert resposta.startswith("A próxima data com vaga é ")
    assert "não há vaga" not in resposta
    assert "07/12/2026" not in resposta
    assert "Esse dia fica bom" in resposta
    assert len(db.listar_agendamentos()) == 1


@pytest.mark.parametrize("texto", [
    "Na segunda-feira não temos vaga. Posso verificar outra data?",
    "07/12/2026 está lotado, quer que eu veja a próxima vaga?",
])
def test_consulta_sem_vaga_oferece_dia_livre_sem_mencionar_ocupado(cliente, texto):
    criar_vaga()
    token = auth.solicitante_ctx.set("5545999990002")
    try:
        assert _reserva("Outro")["ok"]
    finally:
        auth.solicitante_ctx.reset(token)
    consulta = tools.consultar_horarios_disponiveis(data="2026-12-07")
    assert consulta["dia_livre"] is False
    resposta = agente._validar_resposta_agendamento(
        texto, JID_CLIENTE, [_retorno("consultar_horarios_disponiveis", consulta)]
    )
    assert resposta == "A próxima data com vaga é 04/12/2026. Esse dia fica bom para você?"
    assert "07/12/2026" not in resposta
    assert len(db.listar_agendamentos()) == 1


def test_mencao_de_lotacao_sem_consulta_tambem_busca_dia_livre(cliente):
    resposta = agente._validar_resposta_agendamento(
        "A segunda-feira acabou lotando. Posso verificar a próxima data?", JID_CLIENTE, []
    )
    assert resposta == "A próxima data com vaga é 04/12/2026. Esse dia fica bom para você?"


def test_sucesso_informa_data_real_e_reserva_nao_confirmacao(cliente):
    resultado = _reserva()
    resposta = agente._validar_resposta_agendamento(
        "A segunda-feira acabou lotando.", JID_CLIENTE, [_retorno("agendar", resultado)]
    )
    assert resposta == "Seu atendimento está reservado para 07/12/2026."


def test_reserva_existente_nao_autoriza_confirmar_outra_data(cliente):
    _reserva()
    resposta = agente._validar_resposta_agendamento(
        "Seu atendimento está confirmado para 08/12/2026.", JID_CLIENTE, []
    )
    assert "ainda não foi realizado" in resposta


def test_reserva_propria_em_dia_cheio_nao_vira_falta_de_vaga(cliente):
    criar_vaga()
    _reserva()
    resposta = agente._validar_resposta_agendamento(
        "Seu agendamento está confirmado para 07/12/2026.", JID_CLIENTE, []
    )
    assert resposta == "Seu atendimento está reservado para 07/12/2026."


def test_explicacao_de_atendimento_sem_horario_permanece_intacta(cliente):
    texto = "Nosso agendamento é por dia, sem horário individual marcado."
    assert agente._validar_resposta_agendamento(texto, JID_CLIENTE, []) == texto


def test_sem_proxima_vaga_nao_inventa_data(cliente, monkeypatch):
    monkeypatch.setattr(tools, "consultar_horarios_disponiveis", lambda **_: {"dias_disponiveis": []})
    resposta = agente._validar_resposta_agendamento("Reservei para 07/12/2026.", JID_CLIENTE, [])
    assert "Não encontrei vaga" in resposta
    assert "07/12/2026" not in resposta


def test_aviso_de_reserva_existente_nao_vira_sucesso(cliente):
    _reserva()
    aviso = tools.agendar(nome_cliente="Miguel", data="2026-12-08", servico_nome="Revisão")
    assert "aviso" in aviso
    resposta = agente._validar_resposta_agendamento(
        "Agendei para 08/12/2026.", JID_CLIENTE, [_retorno("agendar", aviso)]
    )
    assert "Deseja ajustar essa reserva" in resposta
    assert "08/12/2026" not in resposta
    assert len(db.listar_agendamentos()) == 1


def test_aceite_de_busca_consulta_e_so_oferece_sem_reservar(cliente, monkeypatch):
    historico = [
        ModelRequest(parts=[UserPromptPart(content="Pode ser segunda-feira?")]),
        ModelResponse(parts=[ToolCallPart(
            tool_name="consultar_horarios_disponiveis", args={"data": "2026-12-07"},
            tool_call_id="consulta_anterior",
        )]),
        ModelRequest(parts=[ToolReturnPart(
            tool_name="consultar_horarios_disponiveis",
            content={"data": "2026-12-07", "dia_livre": False},
            tool_call_id="consulta_anterior",
        )]),
        ModelResponse(parts=[TextPart(content="Não temos vaga. Posso verificar a próxima data?")]),
    ]
    db.set_conversa(JID_CLIENTE, agente.ModelMessagesTypeAdapter.dump_json(historico).decode())
    consultas = []

    def consultar(**kwargs):
        consultas.append(kwargs)
        return {"dias_disponiveis": [{"data": "2026-12-08", "vagas_livres": 1}]}

    monkeypatch.setattr(tools, "consultar_horarios_disponiveis", consultar)
    resposta = asyncio.run(agente.responder(JID_CLIENTE, "Pode ser"))
    assert resposta == "A próxima data com vaga é 08/12/2026. Esse dia fica bom para você?"
    assert consultas == [{"telefone_solicitante": JID_CLIENTE}]
    assert db.listar_agendamentos() == []
    memoria = agente._carregar_memoria(JID_CLIENTE)
    assert not agente._aceitou_buscar_proxima_vaga("Pode ser", memoria)
    assert memoria[-1].parts[0].content == resposta
    # Toda chamada gravada deve ter retorno correspondente e vice-versa.
    calls = [p.tool_call_id for m in memoria for p in m.parts if isinstance(p, ToolCallPart)]
    returns = [p.tool_call_id for m in memoria for p in m.parts if isinstance(p, ToolReturnPart)]
    assert calls == returns


def test_responder_persiste_so_a_resposta_corrigida(cliente, monkeypatch):
    mensagens = [
        ModelRequest(parts=[UserPromptPart(content="Pode ser")]),
        ModelResponse(parts=[TextPart(content="Só confirmando: ficou para 07/12/2026.")]),
    ]

    class AgenteFalso:
        def __init__(self, *args, **kwargs):
            pass

        def system_prompt(self, **kwargs):
            return lambda func: func

        async def run(self, *args, **kwargs):
            return SimpleNamespace(
                output=mensagens[-1].parts[0].content,
                new_messages=lambda: mensagens,
                all_messages=lambda: mensagens,
            )

    monkeypatch.setattr(agente, "Agent", AgenteFalso)
    monkeypatch.setattr(agente.ia, "_config", lambda _: SimpleNamespace(
        modelo="fake", base_url="http://localhost", api_key="teste",
    ))
    resposta = asyncio.run(agente.responder(JID_CLIENTE, "Pode ser"))
    assert "ainda não foi realizado" in resposta
    memoria = agente._carregar_memoria(JID_CLIENTE)
    assert memoria[-1].parts[0].content == resposta
    assert "ficou para 07/12/2026" not in db.get_conversa(JID_CLIENTE)
