"""Confirmação de agendamento (resposta ao lembrete) — flag e permissões."""

from datetime import datetime

import pytest

from app import agente, auth, db, tools
from tests.conftest import criar_servico

MANHA = datetime(2026, 8, 17, 9, 0)


@pytest.fixture
def seg_manha(monkeypatch):
    monkeypatch.setattr(tools, "_agora_local", lambda: MANHA)


def _agendar(cliente):
    servico = criar_servico()
    return tools.agendar(
        servico_id=servico.id, nome_cliente="Adrieli", data="2026-08-18"
    )["agendamento"]


def test_confirmar_agendamento_do_proprio_cliente(seg_manha, cliente):
    ag = _agendar(cliente)
    assert db.reservar_lembrete(ag["id"], 0, "2026-08-17T09:00:00")
    assert db.concluir_lembrete(ag["id"], 0, "2026-08-17T09:00:00")
    r = tools.confirmar_agendamento(ag["id"])
    assert r.get("ok") is True
    assert db.get_agendamento(ag["id"]).status == "confirmado"

    # confirmar de novo → já confirmado (sem erro)
    r2 = tools.confirmar_agendamento(ag["id"])
    assert r2.get("ja_confirmado") is True


def test_ia_nao_confirma_reserva_antes_do_lembrete(seg_manha, cliente):
    ag = _agendar(cliente)

    assert ag["status"] == "ativo"
    assert agente._confirmar_lembrete_pendente("Sim, confirmo!") is None
    resultado = tools.confirmar_agendamento(ag["id"])

    assert "erro" in resultado
    registro = db.get_agendamento(ag["id"])
    assert registro.status == "ativo"
    assert registro.confirmado_em == ""
    assert registro.lembretes_enviados == 0
    assert registro.aguardando_confirmacao == 0
    assert registro in db.agendamentos_precisando_lembrete(
        "2026-08-17T09:00", 24
    )


@pytest.mark.parametrize("status", ["ativo", "confirmado"])
def test_lembrete_envia_e_confirma_mesmo_com_confirmacao_antecipada(
    monkeypatch, cliente, status
):
    import asyncio
    from app import tarefas

    ag = db.criar_agendamento(
        nome_cliente="Adrieli", telefone_cliente=cliente,
        inicio="2099-08-18T08:00", fim="2099-08-18T17:00",
    )
    if status == "confirmado":
        assert db.confirmar_agendamento(ag.id)

    envios = []

    async def completar(*args, **kwargs):
        return "Confirma sua presença amanhã?"

    async def enviar(*args, **kwargs):
        envios.append(args)
        return True

    monkeypatch.setattr(tarefas.ia, "completar", completar)
    monkeypatch.setattr(tarefas.whatsapp, "enviar_bolhas", enviar)
    monkeypatch.setattr(tarefas.agente, "registrar_na_memoria", lambda *args: None)
    agora = datetime(2099, 8, 17, 8, 0)
    selecionados = db.agendamentos_precisando_lembrete(agora.isoformat(), 24)
    assert [a.id for a in selecionados] == [ag.id]

    asyncio.run(tarefas._enviar_lembrete(selecionados[0], 0, agora))

    assert len(envios) == 1
    assert db.get_agendamento(ag.id).lembretes_enviados == 1
    assert db.get_agendamento(ag.id).aguardando_confirmacao == 1
    assert agente._confirmar_lembrete_pendente("Sim, confirmo!") is not None
    assert db.get_agendamento(ag.id).status == "confirmado"
    assert db.get_agendamento(ag.id).aguardando_confirmacao == 0
    assert db.agendamentos_precisando_lembrete(agora.isoformat(), 24) == []
    assert not db.reservar_lembrete(ag.id, 0, agora.isoformat())


def test_confirmar_agendamento_negado_para_estranho(seg_manha, cliente):
    ag = _agendar(cliente)
    token = auth.solicitante_ctx.set("5545999990009@s.whatsapp.net")
    try:
        r = tools.confirmar_agendamento(ag["id"])
    finally:
        auth.solicitante_ctx.reset(token)
    assert "erro" in r
    assert db.get_agendamento(ag["id"]).status == "ativo"


def test_confirmar_agendamento_negado_apos_cancelado(seg_manha, cliente):
    ag = _agendar(cliente)
    tools.cancelar(ag["id"])
    r = tools.confirmar_agendamento(ag["id"])
    assert "erro" in r


def test_confirmar_limpa_aguardando_confirmacao(seg_manha, cliente):
    ag = _agendar(cliente)
    with db._lock, db._session() as s:
        a = s.get(db.Agendamento, ag["id"])
        a.aguardando_confirmacao = 1
        s.add(a)
        s.commit()
    tools.confirmar_agendamento(ag["id"])
    assert db.get_agendamento(ag["id"]).aguardando_confirmacao == 0


def test_reagendar_limpa_aguardando_confirmacao(seg_manha, cliente):
    ag = _agendar(cliente)
    with db._lock, db._session() as s:
        a = s.get(db.Agendamento, ag["id"])
        a.aguardando_confirmacao = 1
        s.add(a)
        s.commit()
    r = tools.reagendar(ag["id"], "2026-08-19T09:00")
    assert r.get("ok") is True
    assert db.get_agendamento(ag["id"]).aguardando_confirmacao == 0


def test_resposta_afirmativa_confirma_lembrete_sem_ia(cliente):
    ag = db.criar_agendamento(
        nome_cliente="Adrieli", telefone_cliente=cliente,
        inicio="2099-08-18T08:00", fim="2099-08-18T17:00",
    )
    with db._lock, db._session() as s:
        registro = s.get(db.Agendamento, ag.id)
        registro.aguardando_confirmacao = 1
        s.add(registro)
        s.commit()

    resposta = agente._confirmar_lembrete_pendente("Sim, confirmo!")

    assert resposta == "Pronto, seu agendamento foi confirmado."
    assert db.get_agendamento(ag.id).status == "confirmado"


def test_resposta_vou_comparecer_confirma_lembrete_sem_ia(cliente):
    ag = db.criar_agendamento(
        nome_cliente="Adrieli", telefone_cliente=cliente,
        inicio="2099-08-18T08:00", fim="2099-08-18T17:00",
    )
    with db._lock, db._session() as s:
        registro = s.get(db.Agendamento, ag.id)
        registro.aguardando_confirmacao = 1
        s.add(registro)
        s.commit()

    resposta = agente._confirmar_lembrete_pendente("Sim, vou comparecer!")

    assert resposta == "Pronto, seu agendamento foi confirmado."
    assert db.get_agendamento(ag.id).status == "confirmado"
