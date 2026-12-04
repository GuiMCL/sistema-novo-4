import asyncio
from datetime import datetime

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolReturnPart, UserPromptPart

from app import agente, db, servicos_rapidos, tools
from tests.conftest import JID_CLIENTE, criar_servico


@pytest.fixture(autouse=True)
def expediente(monkeypatch):
    db.substituir_horarios([
        (dia, inicio, fim) for dia in range(5)
        for inicio, fim in [("08:00", "11:30"), ("13:00", "18:00")]
    ])
    monkeypatch.setattr(tools, "_agora_local", lambda: datetime(2026, 12, 4, 15, 38))


@pytest.mark.parametrize("servico", [
    "alinhamento", "balanceamento de rodas", "troca de óleo",
    "troca de filtros", "troca de pastilhas de freio",
    "alinhamento e balanceamento", "troca de óleo e filtros",
])
def test_conversa_rapida_confirma_que_pode_levar_sem_agendar(servico, cliente, monkeypatch):
    def proibido(*args, **kwargs):
        pytest.fail("Serviço rápido não pode consultar vagas, agendar ou depender da IA")

    monkeypatch.setattr(tools, "consultar_horarios_disponiveis", proibido)
    monkeypatch.setattr(tools, "agendar", proibido)
    monkeypatch.setattr(agente.ia, "_config", proibido)
    for mensagem in [f"Vocês fazem {servico}?", "conseguem fazer hoje?\nQual o valor", "Sim", "posso levar o carro?"]:
        resposta = asyncio.run(agente.responder(JID_CLIENTE, mensagem))
        assert "Pode levar o veículo, sim!" in resposta
        assert "ordem de chegada" in resposta
        assert "15:" not in resposta
        assert "próxima data" not in resposta
        assert "11:30" in resposta and "18:00" in resposta
        assert "orçamento no local" in resposta
    assert db.listar_agendamentos() == []
    memoria = agente._carregar_memoria(JID_CLIENTE)
    assert memoria[-1].parts[0].content == resposta


@pytest.mark.parametrize("hora,minuto,aberto,encerrado", [
    (7, 59, False, False), (8, 0, True, False), (11, 29, True, False),
    (11, 30, False, False), (12, 0, False, False), (13, 0, True, False),
    (17, 59, True, False), (18, 0, False, True),
])
def test_expediente_respeita_limites_e_intervalo(monkeypatch, hora, minuto, aberto, encerrado):
    monkeypatch.setattr(tools, "_agora_local", lambda: datetime(2026, 12, 4, hora, minuto))
    consulta = tools.consultar_expediente_servico_rapido()
    assert consulta["aberto_agora"] is aberto
    assert consulta["encerrado_hoje"] is encerrado
    resposta = agente._resposta_servico_rapido("posso levar agora?", ["alinhamento"])
    assert ("Pode levar o veículo, sim!" in resposta) is aberto
    if encerrado:
        assert "já encerrou" in resposta
    elif not aberto:
        assert "dentro do expediente" in resposta


@pytest.mark.parametrize("data", ["2026-12-05", "2026-12-06", "2026-12-25"])
def test_nao_convida_em_sabado_domingo_feriado(data):
    # Mesmo que o painel tenha intervalo, sábado e feriado permanecem fechados.
    db.substituir_horarios([(dia, "08:00", "18:00") for dia in range(6)])
    consulta = tools.consultar_expediente_servico_rapido(data)
    assert consulta["fechado"] is True
    assert consulta["aberto_agora"] is False
    assert consulta["expediente"] == []


def test_dia_fechado_nao_oferece_vaga(cliente):
    db.criar_bloqueio("2026-12-04", None, None, "fechado")
    resposta = asyncio.run(agente.responder(JID_CLIENTE, "Vocês fazem alinhamento?"))
    assert "Não há expediente" in resposta
    assert "Pode levar" not in resposta
    assert "próxima data" not in resposta


def test_sim_preserva_amanha_e_nao_convida_hoje(cliente):
    asyncio.run(agente.responder(JID_CLIENTE, "Vocês fazem alinhamento?"))
    resposta = asyncio.run(agente.responder(JID_CLIENTE, "posso levar amanhã?"))
    assert "Não há expediente" in resposta  # amanhã é sábado
    resposta = asyncio.run(agente.responder(JID_CLIENTE, "sim"))
    assert "Não há expediente" in resposta
    assert "Pode levar" not in resposta


@pytest.mark.parametrize("novo_pedido", [
    "preciso de revisão geral", "qual valor do pneu?", "alinhamento e revisão",
    "troca de óleo e diagnóstico de barulho", "alinhamento e troca de pneu",
    "quero falar com financeiro", "como funciona o alinhamento?",
])
def test_mudanca_de_assunto_e_pedidos_mistos_saem_do_fluxo_rapido(novo_pedido):
    historico = [ModelRequest(parts=[UserPromptPart(content="Vocês fazem alinhamento?")])]
    assert agente._contexto_servico_rapido(novo_pedido, historico) == []


def test_resposta_errada_antiga_nao_muda_modalidade(cliente, monkeypatch):
    historico = [
        ModelRequest(parts=[UserPromptPart(content="Vocês fazem balanceamento?")]),
        ModelResponse(parts=[TextPart(content="Posso consultar uma data com vaga?")]),
    ]
    db.set_conversa(JID_CLIENTE, agente.ModelMessagesTypeAdapter.dump_json(historico).decode())
    monkeypatch.setattr(tools, "consultar_horarios_disponiveis", lambda **_: pytest.fail("consulta de agenda"))
    resposta = asyncio.run(agente.responder(JID_CLIENTE, "sim"))
    assert "Pode levar o veículo, sim!" in resposta
    assert "balanceamento" in resposta.lower()


@pytest.mark.parametrize("nome", ["Alinhamento", "Balanceamento de rodas", "Troca de óleo", "Troca de pastilhas de freio"])
def test_ferramentas_nao_reservam_servico_rapido(nome, cliente):
    servico = criar_servico(nome)
    consulta = tools.consultar_horarios_disponiveis(servico_id=servico.id)
    assert consulta["necessita_agendamento"] is False
    assert "dias_disponiveis" not in consulta
    reserva = tools.agendar(nome_cliente="Maria", data="2026-12-07", servico_id=servico.id)
    assert reserva["necessita_agendamento"] is False
    livre = tools.agendar(nome_cliente="Maria", data="2026-12-07", servico_nome=nome)
    assert livre["necessita_agendamento"] is False
    assert db.listar_agendamentos() == []


def test_curta_duracao_nao_define_servico_rapido():
    servico = criar_servico("Diagnóstico do motor", duracao=10)
    assert not servicos_rapidos.somente_rapidos(servico.nome)
    consulta = tools.consultar_horarios_disponiveis(servico_id=servico.id)
    assert "dias_disponiveis" in consulta


def test_tentativa_da_ia_de_reservar_rapido_corrige_resposta(cliente):
    retorno = tools.agendar(nome_cliente="Maria", data="2026-12-07", servico_nome="Troca de óleo")
    mensagens = [ModelRequest(parts=[ToolReturnPart(tool_name="agendar", content=retorno)])]
    resposta = agente._validar_resposta_agendamento("Reservei para 07/12/2026.", JID_CLIENTE, mensagens)
    assert "ordem de chegada" in resposta
    assert "de 07/12/2026" in resposta
    assert "reservado" not in resposta
    assert db.listar_agendamentos() == []


def test_pedido_misto_nao_perde_reserva_do_outro_servico(cliente):
    reserva = tools.agendar(nome_cliente="Maria", data="2026-12-07", servico_nome="Revisão geral")
    rapido = tools.agendar(nome_cliente="Maria", data="2026-12-07", servico_nome="Troca de óleo")
    mensagens = [ModelRequest(parts=[
        ToolReturnPart(tool_name="agendar", content=reserva),
        ToolReturnPart(tool_name="agendar", content=rapido),
    ])]
    resposta = agente._validar_resposta_agendamento("Concluído.", JID_CLIENTE, mensagens)
    assert "reservado para 07/12/2026" in resposta
    assert "Troca de óleo: atendimento por ordem de chegada" in resposta
    assert len(db.listar_agendamentos()) == 1
