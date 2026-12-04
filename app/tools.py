"""Definição das ferramentas (tools) MCP — adaptadas para vagas + multi-instância.

Agrupadas por nível de permissão:
  - Abertas:           qualquer cliente
  - Dono ou próprio:   remarcar / cancelar
  - Dono:              gestão e visão completa
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from . import auth, db, notificacoes, waiaconnect, servicos_rapidos
from .phone import mesmo_numero, normalizar

log = logging.getLogger("tools")

mcp = FastMCP(
    "agendamentos",
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def _agora_local() -> datetime:
    cfg = db.get_config()
    try:
        tz = ZoneInfo(cfg.fuso)
    except Exception:
        tz = ZoneInfo("America/Sao_Paulo")
    return datetime.now(tz).replace(tzinfo=None)


# Duração assumida quando o agendamento é por sintoma/descrição, sem serviço
# cadastrado (sem serviço, não há duração definida — assume-se 1h por padrão).
DURACAO_PADRAO = 60


def _vagas_ocupadas_em(dia: date, ignorar_telefone: str | None = None) -> int:
    """Nº de agendamentos vigentes que ocupam vaga em `dia` (agendamento é por DIA INTEIRO).

    `ignorar_telefone` desconsidera os agendamentos do próprio solicitante — o
    dia que ele já tem reservado não conta como ocupado para ele.
    """
    prefixo = dia.isoformat()
    n = 0
    for a in db.listar_agendamentos():
        if a.inicio[:10] == prefixo and a.status in db.STATUS_VIGENTES:
            if ignorar_telefone and mesmo_numero(a.telefone_cliente, ignorar_telefone):
                continue
            n += 1
    return n


def _proxima_data_disponivel(
    inicio: date,
    quantidade_dias: int,
    total_vagas: int,
    telefone: str | None,
    agora: datetime,
) -> dict | None:
    """Busca a primeira data válida depois de `inicio`, sem sugerir fechamentos."""
    for deslocamento in range(max(0, quantidade_dias)):
        dia = inicio + timedelta(days=deslocamento)
        candidato = dia.isoformat()
        if not db.pode_agendar_no_dia(dia, agora) or db.dia_bloqueado(dia):
            continue
        intervalos = db.horarios_do_dia(dia.weekday())
        if not intervalos:
            continue
        ini = f"{candidato}T{intervalos[0].inicio}"
        fim = f"{candidato}T{intervalos[-1].fim}"
        if not db.horario_disponivel(ini, fim, ignorar_telefone=telefone):
            continue
        ocupadas = _vagas_ocupadas_em(dia, ignorar_telefone=telefone)
        return {
            "data": candidato,
            "dia_semana": ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo")[dia.weekday()],
            "vagas_livres": max(0, total_vagas - ocupadas),
        }
    return None


_NOMES_GENERICOS = {
    "cliente", "o cliente", "a cliente", "cliente novo", "novo cliente",
    "sem nome", "desconhecido", "desconhecida", "nome", "usuario", "usuário",
    "n/a", "na", "-", "?", "x", "teste", "test",
}


def _nome_generico(nome: str | None) -> bool:
    return not nome or nome.strip().lower() in _NOMES_GENERICOS


def _erro(msg: str, tool: str, **ctx) -> dict:
    """Resposta de erro de tool que também deixa rastro no log.

    Sem isto a IA recebia só o texto do erro e o cliente ouvia "falha no
    registro", sem nenhum registro no servidor de POR QUE não registrou — e o
    pydantic-ai engole exceção de tool em retry silencioso, então dá para ler o
    motivo exato no próximo log.
    """
    log.warning("tool %s recusou: %s | %s", tool, msg, ctx or "")
    return {"erro": msg}


# ---------------------------------------------------------------------------
# Tools ABERTAS
# ---------------------------------------------------------------------------


@mcp.tool()
def consultar_expediente_servico_rapido(data: str = "") -> dict:
    """Consulta expediente para serviços por ordem de chegada, sem consultar vagas.

    Sem data consulta hoje. Com data use YYYY-MM-DD. aberto_agora só vale
    para hoje e respeita intervalo de almoço, fechamento, sábado e feriados.
    Se aberto_agora=true, confirme que o cliente pode levar o veículo.
    """
    agora = _agora_local()
    try:
        dia = date.fromisoformat(data) if data else agora.date()
    except ValueError:
        return {"erro": "Data inválida. Use YYYY-MM-DD."}
    horarios = db.horarios_do_dia(dia.weekday())
    fechado = (
        dia.weekday() == db.DIA_FECHADO_SABADO or bool(db.feriado_nacional(dia))
        or db.dia_bloqueado(dia) or not horarios
    )
    relogio = agora.strftime("%H:%M")
    return {
        "modalidade": "ordem_de_chegada",
        "necessita_agendamento": False,
        "data": dia.isoformat(),
        "fechado": fechado,
        "aberto_agora": not fechado and dia == agora.date() and any(
            h.inicio <= relogio < h.fim for h in horarios
        ),
        "encerrado_hoje": not fechado and dia == agora.date() and relogio >= max(h.fim for h in horarios),
        "expediente": [] if fechado else [{"inicio": h.inicio, "fim": h.fim} for h in horarios],
        "orientacao": "Atendimento por ordem de chegada, sem reserva de vaga. Pode levar o veículo dentro do expediente.",
    }


def _orientacao_servico_rapido(nome: str, data: str = "") -> dict | None:
    if not servicos_rapidos.somente_rapidos(nome):
        return None
    return {
        **consultar_expediente_servico_rapido(data),
        "servicos": servicos_rapidos.identificar(nome),
    }


@mcp.tool()
def listar_servicos() -> list[dict]:
    """Lista os serviços disponíveis com descrição, valor e duração."""
    return [db.como_dict(s) for s in db.listar_servicos_ativos()]


@mcp.tool()
def listar_vagas() -> list[dict]:
    """Lista as vagas/boxes de atendimento disponíveis."""
    return [db.como_dict(v) for v in db.listar_vagas()]


@mcp.tool()
def consultar_horarios_disponiveis(
    data: str = "",
    servico_id: int | None = None,
    quantidade_dias: int = 14,
    telefone_solicitante: str | None = None,
) -> dict:
    """Verifica disponibilidade de agendamento.

    O agendamento é por DIA INTEIRO (o cliente ocupa uma vaga/box o dia todo),
    então a disponibilidade é por dia, não por horário de relógio.

    - SEM `data`: retorna APENAS o primeiro dia com expediente e vaga livre
      (procurando até `quantidade_dias` dias à frente), começando em amanhã —
      hoje nunca é sugerido automaticamente. Hoje só é consultado com `data`
      explícita.
      Dias que o próprio cliente JÁ TEM agendamento saem em `dias_do_cliente`
      (marcados como dele) e NÃO aparecem como vaga livre.
    - COM `data` (formato YYYY-MM-DD): retorna se o dia tem vaga livre, quantas
      vagas sobram e os horários em que há capacidade. Se o próprio cliente já
      tem agendamento nesse dia, retorna `dia_ja_reservado: true` (o dia dele
      não aparece lotado — ele já está reservado).

    `servico_id` é opcional: ajusta a duração do passo dos horários, mas NÃO
    muda a capacidade (definida pelo nº de vagas/boxes).
    """
    servico = None
    if servico_id is not None:
        servico = db.get_servico(servico_id)
        if not servico:
            return {"erro": "Serviço não encontrado."}

    rapido = _orientacao_servico_rapido(servico.nome, data) if servico else None
    if rapido:
        return rapido

    vagas = db.listar_vagas()
    total_vagas = len(vagas) or 1
    nome_servico = servico.nome if servico else ""

    tel = auth.requester(telefone_solicitante)
    agora = _agora_local()
    meus_vigentes = (
        [a for a in db.agendamentos_do_telefone(tel)
         if db.agendamento_em_vigencia(a, agora)]
        if tel
        else []
    )

    # Modo 1: sem data → retorna somente o próximo dia disponível
    if not data.strip():
        agora = _agora_local()
        dias_disponiveis: list[dict] = []
        # Regra comercial: a busca automática nunca oferece o dia atual,
        # mesmo que ainda exista expediente e vaga. Hoje exige pedido explícito.
        for i in range(1, max(1, quantidade_dias) + 1):
            candidato = (agora.date() + timedelta(days=i)).isoformat()
            dia = date.fromisoformat(candidato)
            # Regra de expediente: dia sem funcionamento OU hoje já encerrado
            # NÃO pode ser agendado — nunca sugira essas datas.
            if not db.pode_agendar_no_dia(dia, agora):
                continue
            # Feriados e fechamentos cadastrados como bloqueio de dia inteiro
            # nunca podem aparecer como sugestão de vaga.
            if db.dia_bloqueado(dia):
                continue
            intervalos = db.horarios_do_dia(dia.weekday())
            if not intervalos:
                continue
            # Dia do próprio cliente → vai só para `dias_do_cliente`, nunca
            # aparece como vaga nova.
            if any(a.inicio.startswith(candidato) for a in meus_vigentes):
                continue
            ini = f"{candidato}T{intervalos[0].inicio}"
            fim = f"{candidato}T{intervalos[-1].fim}"
            if db.horario_disponivel(ini, fim, ignorar_telefone=tel):
                ocupadas = _vagas_ocupadas_em(dia, ignorar_telefone=tel)
                dias_disponiveis.append(
                    {
                        "data": candidato,
                        "dia_semana": ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo")[dia.weekday()],
                        "vagas_livres": max(0, total_vagas - ocupadas),
                    }
                )
                # A IA deve oferecer somente a vaga mais próxima. O parâmetro
                # quantidade_dias define apenas o horizonte da busca.
                break
        hoje_iso = agora.date().isoformat()
        dias_do_cliente = [
            {
                "data": a.inicio[:10],
                "dia_semana": ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo")[
                    date.fromisoformat(a.inicio[:10]).weekday()
                ],
                "id": a.id,
                "servico_id": a.servico_id,
                "status": a.status,
                "veiculo": a.veiculo,
                "placa": a.placa,
            }
            for a in meus_vigentes
            if a.inicio[:10] >= hoje_iso
        ]
        return {
            "data": "",
            "servico": nome_servico,
            "dias_disponiveis": dias_disponiveis,
            "dias_do_cliente": dias_do_cliente,
            "total_vagas": total_vagas,
        }

    try:
        dia = date.fromisoformat(data)
    except ValueError:
        return {"erro": "Data inválida. Use o formato YYYY-MM-DD."}

    if dia.weekday() == db.DIA_FECHADO_SABADO:
        return {
            "data": data,
            "servico": nome_servico,
            "dia_livre": False,
            "pode_agendar": False,
            "vagas_livres": 0,
            "horarios": [],
            "total_vagas": total_vagas,
            "aviso": "A empresa não realiza agendamentos aos sábados. Consulte outra data.",
        }

    feriado = db.feriado_nacional(dia)
    if feriado:
        proxima = _proxima_data_disponivel(
            dia + timedelta(days=1), quantidade_dias, total_vagas, tel, agora
        )
        return {
            "data": data,
            "servico": nome_servico,
            "dia_livre": False,
            "pode_agendar": False,
            "vagas_livres": 0,
            "horarios": [],
            "total_vagas": total_vagas,
            "motivo_fechamento": feriado,
            "proxima_data_disponivel": proxima,
            "aviso": "Sem expediente nesta data: feriado nacional. Consulte a próxima data disponível.",
        }

    if db.dia_bloqueado(dia):
        proxima = _proxima_data_disponivel(
            dia + timedelta(days=1), quantidade_dias, total_vagas, tel, agora
        )
        return {
            "data": data,
            "servico": nome_servico,
            "dia_livre": False,
            "pode_agendar": False,
            "vagas_livres": 0,
            "horarios": [],
            "total_vagas": total_vagas,
            "motivo_fechamento": db.motivo_dia_bloqueado(dia),
            "proxima_data_disponivel": proxima,
            "aviso": "Sem expediente nesta data (feriado ou dia fechado). Consulte a próxima data disponível.",
        }

    agora = _agora_local()
    if dia <= agora.date():
        return {
            "data": data,
            "servico": nome_servico,
            "dia_livre": False,
            "pode_agendar": False,
            "vagas_livres": 0,
            "horarios": [],
            "total_vagas": total_vagas,
            "aviso": "Não é possível agendar no dia atual ou em data passada. A primeira data disponível é amanhã.",
        }

    intervalos = db.horarios_do_dia(dia.weekday())
    if not intervalos:
        return {"data": data, "servico": nome_servico, "horarios": [], "aviso": "Sem expediente neste dia (fechado)."}

    pode_agendar = db.pode_agendar_no_dia(dia, agora)
    aviso = ""
    if not pode_agendar and dia == agora.date():
        aviso = "Hoje já encerrou o expediente — não é possível agendar para hoje. Ofereça um dos próximos dias com vaga."

    # O próprio solicitante já tem agendamento vigente neste dia → o dia é dele.
    meus_no_dia = [a for a in meus_vigentes if a.inicio.startswith(data)]
    dia_ja_reservado = bool(meus_no_dia)
    if dia_ja_reservado:
        aviso = (
            "Este dia já está RESERVADO para o próprio cliente. NÃO diga que "
            "acabaram as vagas nem ofereça como nova vaga: informe que ele já "
            "está reservado neste dia (pode confirmar com confirmar_agendamento "
            "ou ajustar o atendimento)."
        )

    livres: list[dict] = []
    passo = timedelta(minutes=servico.duracao_min if servico else DURACAO_PADRAO)
    for janela in intervalos:
        atual = datetime.fromisoformat(f"{data}T{janela.inicio}")
        limite = datetime.fromisoformat(f"{data}T{janela.fim}")
        while atual + passo <= limite:
            ini = atual.isoformat(timespec="minutes")
            fim = (atual + passo).isoformat(timespec="minutes")
            if atual >= agora:
                # Conta ocupados no período (sem contar os do próprio solicitante)
                ocupados = 0
                for a in db.listar_agendamentos():
                    if a.status not in db.STATUS_VIGENTES:
                        continue
                    if tel and mesmo_numero(a.telefone_cliente, tel):
                        continue
                    a_ini = datetime.fromisoformat(a.inicio)
                    a_fim = datetime.fromisoformat(a.fim)
                    if a_ini < datetime.fromisoformat(fim) and datetime.fromisoformat(ini) < a_fim:
                        ocupados += 1
                vagas_livres = max(0, total_vagas - ocupados)
                if vagas_livres > 0:
                    livres.append({"horario": atual.strftime("%H:%M"), "vagas": vagas_livres})
            atual += passo

    return {
        "data": data,
        "servico": nome_servico,
        "dia_livre": len(livres) > 0,
        "pode_agendar": pode_agendar,
        "aviso": aviso,
        "dia_ja_reservado": dia_ja_reservado,
        "meus_agendamentos_no_dia": [
            {
                "id": a.id,
                "servico_id": a.servico_id,
                "status": a.status,
                "veiculo": a.veiculo,
                "placa": a.placa,
                "observacoes": a.observacoes,
            }
            for a in meus_no_dia
        ],
        "vagas_livres": max(0, total_vagas - _vagas_ocupadas_em(dia, ignorar_telefone=tel)),
        "horarios": livres,
        "total_vagas": total_vagas,
    }


@mcp.tool()
def agendar(
    nome_cliente: str,
    data: str,
    servico_id: int | None = None,
    servico_nome: str = "",
    veiculo: str = "",
    placa: str = "",
    observacoes: str = "",
    confirmar_existente: bool = False,
    telefone_solicitante: str | None = None,
) -> dict:
    """Agenda um serviço para uma data. `data` no formato YYYY-MM-DD.
    A vaga é auto-atribuída. O cliente ocupa uma vaga (box) no DIA inteiro.

    `servico_id` é OPCIONAL. Se houver mais de um serviço no catálogo, escolha o
    mais próximo. Se o catálogo estiver vazio — ou se o cliente só descreveu o
    que precisa sem nomear serviço nenhum — **agende assim mesmo** passando só
    `servico_nome` com o que o cliente disse. NÃO pergunte ao cliente qual
    serviço é: ele não conhece o catálogo, e insistir nisso impede o
    agendamento. É o mesmo caminho do formulário manual do painel.

    Para oficina: informe `veiculo` (modelo do carro) e `placa` se o cliente
    mencionar. O telefone do cliente é o do solicitante (injetado pelo pipeline).

    Se o cliente JÁ TIVER um agendamento ativo, a tool devolve um aviso — só
    prossiga passando `confirmar_existente=true` com confirmação EXPLÍCITA do
    cliente de que ele quer um NOVO atendimento (nunca para "sintomas novos").
    """
    tel = auth.requester(telefone_solicitante)
    if not tel:
        return auth.NEGADO_SEM_SOLICITANTE
    if _nome_generico(nome_cliente):
        return {"erro": "Nome ausente ou genérico. Pergunte o nome real do cliente antes de agendar."}
    # Sem catálogo (ou com o cliente apenas descrevendo o problema) o serviço vai
    # por texto livre: `servico_id` é anulável e o nome fica em `servico_nome`.
    servico = db.get_servico(servico_id) if servico_id is not None else None
    if servico_id is not None and not servico:
        return _erro("Serviço não encontrado.", "agendar", servico_id=servico_id,
                     catalogo=[s.id for s in db.listar_servicos_ativos()])
    rapido = _orientacao_servico_rapido(" ".join([
        servico.nome if servico else "", servico_nome, observacoes,
    ]), data)
    if rapido:
        return rapido
    try:
        dia = date.fromisoformat(data)
    except ValueError:
        return {"erro": "Data inválida. Use YYYY-MM-DD."}

    if dia.weekday() == db.DIA_FECHADO_SABADO:
        return {"erro": "A empresa não realiza agendamentos aos sábados. Escolha outra data."}

    agora = _agora_local()
    if dia <= agora.date():
        return {"erro": (
            "Não é possível agendar no dia atual. A primeira data permitida é amanhã."
            if dia == agora.date() else "Não é possível agendar para uma data passada."
        )}
    if not db.pode_agendar_no_dia(dia, agora):
        if dia == agora.date():
            return {
                "erro": "Hoje não é mais possível agendar: o expediente já encerrou. "
                "Consulte consultar_horarios_disponiveis (sem data) e ofereça o próximo dia com vaga."
            }
        return _erro("Sem expediente nesta data (fechada).", "agendar", data=data,
                     n_horarios=len(db.listar_horarios()),
                     dia_semana=dia.weekday())
    if db.dia_bloqueado(dia):
        return _erro("Sem expediente nesta data (fechada por bloqueio).", "agendar", data=data)

    # Defesa contra agendamento duplicado: o cliente já tem agendamento(s)
    # ativo(s). Sintomas novos NÃO são novo agendamento — só avança com
    # confirmação explícita (confirmar_existente) de um novo atendimento.
    existentes = db.agendamentos_do_telefone(tel)
    existentes_vigentes = [a for a in existentes if db.agendamento_em_vigencia(a, agora)]
    if existentes_vigentes:
        if any(a.inicio.startswith(dia.isoformat()) for a in existentes_vigentes):
            return {
                "erro": "Este cliente já tem um agendamento ATIVO nesta mesma data. "
                "Não crie outro — se o cliente trouxe sintomas/detalhes novos, registre em "
                "atualizar_observacoes no agendamento existente."
            }
        if not confirmar_existente:
            return {
                "aviso": "Este cliente JÁ TEM um agendamento ativo. Antes de criar outro, "
                "confirme com o cliente se ele quer REALMENTE um novo atendimento (serviço e "
                "dia diferentes). Somente com confirmação explícita chame agendar novamente "
                "com confirmar_existente=true. Sintomas novos do mesmo carro não geram novo agendamento.",
                "agendamentos_existentes": [
                    {
                        "id": a.id,
                        "data": a.inicio[:10],
                        "servico_id": a.servico_id,
                        "status": a.status,
                        "veiculo": a.veiculo,
                        "placa": a.placa,
                        "observacoes": a.observacoes,
                    }
                    for a in existentes_vigentes
                ],
                "agendamento_novo": {"servico_id": servico_id, "data": data},
            }

    # Usa o horário de funcionamento do dia para definir inicio/fim
    horarios = db.horarios_do_dia(dia.weekday())
    if not horarios:
        return _erro("Sem expediente nesta data.", "agendar", data=data,
                     n_horarios=len(db.listar_horarios()))
    primeiro = horarios[0]
    ultimo = horarios[-1]
    dt_inicio = datetime.combine(dia, time.fromisoformat(primeiro.inicio))
    dt_fim = datetime.combine(dia, time.fromisoformat(ultimo.fim))

    ag = db.criar_agendamento(
        servico_id=servico_id,
        telefone_cliente=normalizar(tel) or tel,
        nome_cliente=nome_cliente,
        inicio=dt_inicio.isoformat(timespec="minutes"),
        fim=dt_fim.isoformat(timespec="minutes"),
        veiculo=veiculo,
        placa=placa.upper(),
        observacoes=observacoes,
        # Sem catálogo, o que o cliente descreveu vira o nome do serviço — mesmo
        # caminho do formulário manual. Sem isso o agendamento não era criado.
        servico_nome=(servico.nome if servico else servico_nome.strip()),
        descricao=(servico_nome.strip() if servico else ""),
        origem="bot",
    )
    if not ag:
        return _erro("Todas as vagas ocupadas nesta data. Escolha outro dia.", "agendar",
                     data=data, vagas=len(db.listar_vagas()))
    notificacoes.notificar_dono("agendado", ag, tel)

    vaga_nome = ""
    if ag.vaga_id:
        v = db.get_vaga(ag.vaga_id)
        vaga_nome = v.nome if v else ""
    resultado = db.como_dict(ag)
    resultado["vaga_nome"] = vaga_nome
    return {"ok": True, "agendamento": resultado}


@mcp.tool()
def meus_agendamentos(telefone_solicitante: str | None = None) -> list[dict]:
    """Lista os agendamentos ativos do próprio solicitante."""
    tel = auth.requester(telefone_solicitante)
    if not tel:
        return [auth.NEGADO_SEM_SOLICITANTE]
    agora = _agora_local()
    return [
        db.como_dict(a)
        for a in db.agendamentos_do_telefone(tel)
        if db.agendamento_em_vigencia(a, agora)
    ]


@mcp.tool()
def confirmar_agendamento(
    agendamento_id: int,
    telefone_solicitante: str | None = None,
) -> dict:
    """Confirma um agendamento (status → "confirmado").

    Use quando o cliente responde SIM a um lembrete de confirmação ("sim",
    "confirmo", "ok", "fechou"). Antes do lembrete, apenas reserve com agendar;
    não confirme a presença durante a criação da reserva. Só o
    próprio cliente (ou o dono) confirma. Isso NUNCA é um novo atendimento.
    """
    if not auth.pode_mexer_no_agendamento(telefone_solicitante, agendamento_id):
        return auth.NEGADO_PROPRIO
    ag = db.get_agendamento(agendamento_id)
    if not ag or ag.status not in db.STATUS_VIGENTES:
        return {"erro": "Agendamento não encontrado ou não está mais ativo."}
    if ag.status == "confirmado":
        if ag.aguardando_confirmacao:
            if not db.confirmar_agendamento(agendamento_id):
                return {"erro": "Não foi possível confirmar o agendamento."}
            ag = db.get_agendamento(agendamento_id)
        return {"ok": True, "ja_confirmado": True, "agendamento": db.como_dict(ag)}
    if not auth.eh_dono(telefone_solicitante) and not (
        ag.aguardando_confirmacao or ag.lembretes_enviados > 0
    ):
        return {"erro": (
            "O agendamento já está reservado. A confirmação de presença só deve "
            "ser registrada após o envio do lembrete do dia anterior. "
            "Não chame confirmar_agendamento ao criar a reserva."
        )}
    if not db.confirmar_agendamento(agendamento_id):
        return {"erro": "Não foi possível confirmar o agendamento."}
    atualizado = db.get_agendamento(agendamento_id)
    notificacoes.notificar_dono("confirmado", atualizado, auth.requester(telefone_solicitante))
    return {"ok": True, "agendamento": db.como_dict(atualizado)}


# ---------------------------------------------------------------------------
# Tools DONO ou PRÓPRIO CLIENTE
# ---------------------------------------------------------------------------


def _enfileirar_aviso_cliente(ag, acao: str, telefone_solicitante: str | None, inicio_anterior: str | None = None) -> bool:
    if not auth.eh_dono(telefone_solicitante):
        return False
    if mesmo_numero(ag.telefone_cliente, db.get_config().telefone_dono):
        return False
    db.criar_aviso_cliente(ag, acao, _agora_local().isoformat(timespec="minutes"), inicio_anterior=inicio_anterior)
    return True


@mcp.tool()
def reagendar(
    agendamento_id: int,
    novo_inicio: str,
    avisar_cliente: bool = False,
    telefone_solicitante: str | None = None,
) -> dict:
    """Remarca um agendamento."""
    if not auth.pode_mexer_no_agendamento(telefone_solicitante, agendamento_id):
        return auth.NEGADO_PROPRIO
    ag = db.get_agendamento(agendamento_id)
    if not ag:
        return {"erro": "Agendamento não encontrado."}
    inicio_anterior = ag.inicio
    servico = db.get_servico(ag.servico_id) if ag.servico_id else None
    try:
        dt_inicio = datetime.fromisoformat(novo_inicio)
    except ValueError:
        return {"erro": "Horário inválido. Use YYYY-MM-DDTHH:MM."}
    agora = _agora_local()
    if dt_inicio.date() <= agora.date():
        return {"erro": (
            "Não é possível remarcar para o dia atual. A primeira data permitida é amanhã."
            if dt_inicio.date() == agora.date() else "Não é possível remarcar para uma data passada."
        )}
    dt_fim = dt_inicio + timedelta(minutes=servico.duracao_min if servico else 60)
    if not db.dentro_do_funcionamento(dt_inicio, dt_fim):
        return {"erro": "Fora do horário de funcionamento."}
    novo_fim = dt_fim.isoformat(timespec="minutes")
    if not db.reagendar_agendamento(agendamento_id, dt_inicio.isoformat(timespec="minutes"), novo_fim):
        return {"erro": "Novo horário indisponível (todas as vagas ocupadas)."}
    atualizado = db.get_agendamento(agendamento_id)
    notificacoes.notificar_dono("reagendado", atualizado, auth.requester(telefone_solicitante))
    resultado = {"ok": True, "agendamento": db.como_dict(atualizado)}
    if avisar_cliente and _enfileirar_aviso_cliente(atualizado, "reagendado", telefone_solicitante, inicio_anterior=inicio_anterior):
        resultado["cliente_sera_avisado"] = True
    return resultado


@mcp.tool()
def cancelar(
    agendamento_id: int,
    avisar_cliente: bool = False,
    telefone_solicitante: str | None = None,
) -> dict:
    """Cancela um agendamento."""
    if not auth.pode_mexer_no_agendamento(telefone_solicitante, agendamento_id):
        return auth.NEGADO_PROPRIO
    ag = db.get_agendamento(agendamento_id)
    if not db.cancelar_agendamento(agendamento_id):
        return {"erro": "Agendamento não encontrado ou já cancelado."}
    notificacoes.notificar_dono("cancelado", ag, auth.requester(telefone_solicitante))
    resultado = {"ok": True}
    if avisar_cliente and _enfileirar_aviso_cliente(ag, "cancelado", telefone_solicitante):
        resultado["cliente_sera_avisado"] = True
    return resultado


@mcp.tool()
def atualizar_observacoes(
    agendamento_id: int,
    texto: str,
    telefone_solicitante: str | None = None,
) -> dict:
    """Acrescenta observações (sintomas, detalhes, preferências) a um agendamento ativo.

    Use quando o cliente já tem um agendamento e traz uma informação NOVA sobre
    ele (ex.: "está vazando óleo", "o ar não gela") — em vez de criar um novo
    agendamento, anexe o relato ao atendimento atual para a equipe avaliar.
    Só o dono ou o próprio cliente do agendamento podem alterar.
    """
    if not auth.pode_mexer_no_agendamento(telefone_solicitante, agendamento_id):
        return auth.NEGADO_PROPRIO
    ag = db.atualizar_observacoes(agendamento_id, texto)
    if not ag:
        return {"erro": "Agendamento não encontrado ou já cancelado."}
    return {"ok": True, "agendamento": db.como_dict(ag)}


@mcp.tool()
def atualizar_dados_veiculo(
    agendamento_id: int,
    veiculo: str | None = None,
    placa: str | None = None,
    modelo: str | None = None,
    ano: str | None = None,
    telefone_solicitante: str | None = None,
) -> dict:
    """Atualiza veículo/placa/modelo/ano de um agendamento ATIVO existente.

    Use quando o cliente informa o carro de um atendimento que JÁ está
    agendado (ex.: "Onix 2012/2013", "Placa AWG4F79") — anexa ao agendamento
    atual, NUNCA crie outro. Só o dono ou o próprio cliente podem alterar.
    """
    if not auth.pode_mexer_no_agendamento(telefone_solicitante, agendamento_id):
        return auth.NEGADO_PROPRIO
    if not any(v is not None for v in (veiculo, placa, modelo, ano)):
        return {"erro": "Informe ao menos um dado do veículo (veiculo, placa, modelo ou ano)."}
    ag = db.atualizar_dados_veiculo(
        agendamento_id,
        veiculo=veiculo,
        placa=placa,
        modelo=modelo,
        ano=ano,
    )
    if not ag:
        return {"erro": "Agendamento não encontrado ou já cancelado."}
    return {"ok": True, "agendamento": db.como_dict(ag)}


# ---------------------------------------------------------------------------
# Tools DONO
# ---------------------------------------------------------------------------


def _validar_periodo(data: str, data_fim: str | None) -> dict | None:
    try:
        ini = date.fromisoformat(data)
        fim = date.fromisoformat(data_fim) if data_fim else ini
    except ValueError:
        return {"erro": "Data inválida. Use o formato YYYY-MM-DD."}
    if fim < ini:
        return {"erro": "A data final é anterior à inicial."}
    return None


@mcp.tool()
def fechar_data(data: str, data_fim: str | None = None, motivo: str = "", telefone_solicitante: str | None = None) -> dict:
    """[DONO] Fecha um dia ou período inteiro."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    if erro := _validar_periodo(data, data_fim):
        return erro
    b = db.criar_bloqueio(data=data, inicio=None, fim=None, motivo=motivo, data_fim=data_fim)
    return {"ok": True, "bloqueio": db.como_dict(b)}


@mcp.tool()
def abrir_data(data: str, data_fim: str | None = None, telefone_solicitante: str | None = None) -> dict:
    """[DONO] Reabre dia ou período."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    if erro := _validar_periodo(data, data_fim):
        return erro
    removidos = db.remover_bloqueio_por_data(data, data_fim)
    return {"ok": True, "removidos": removidos}


@mcp.tool()
def bloquear_horario(data: str, inicio: str, fim: str, motivo: str = "", data_fim: str | None = None, telefone_solicitante: str | None = None) -> dict:
    """[DONO] Bloqueia um intervalo de horas."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    if erro := _validar_periodo(data, data_fim):
        return erro
    b = db.criar_bloqueio(data=data, inicio=inicio, fim=fim, motivo=motivo, data_fim=data_fim)
    return {"ok": True, "bloqueio": db.como_dict(b)}


@mcp.tool()
def remanejar_dia(data: str, acao: str = "remarcar", motivo: str = "", telefone_solicitante: str | None = None) -> dict:
    """[DONO] Fecha o dia e contata clientes."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    if acao not in ("remarcar", "cancelar"):
        return {"erro": 'Ação inválida: use "remarcar" ou "cancelar".'}
    if erro := _validar_periodo(data, None):
        return erro
    db.criar_bloqueio(data=data, inicio=None, fim=None, motivo=motivo or "imprevisto do dono", data_fim=None)
    dono = db.get_config().telefone_dono
    afetados = [a for a in db.listar_agendamentos() if a.inicio.startswith(data)]
    agora = _agora_local().isoformat(timespec="minutes")
    contatados = 0
    for a in afetados:
        if acao == "cancelar":
            db.cancelar_agendamento(a.id)
        if mesmo_numero(a.telefone_cliente, dono):
            continue
        db.criar_tarefa(tipo="contatar_cliente", telefone_alvo=a.telefone_cliente, payload={"agendamento_id": a.id, "acao": acao, "motivo": motivo}, agendado_para=agora)
        contatados += 1
    return {"ok": True, "data": data, "acao": acao, "dia_fechado": True, "agendamentos_afetados": len(afetados), "clientes_a_contatar": contatados}


@mcp.tool()
def transferir_atendimento(destino: str, telefone_solicitante: str | None = None) -> dict:
    """Transfere o atendimento para outro setor/departamento (ex.: financeiro, suporte).

    Envia um aviso ao setor de destino, pausa o bot para o cliente e registra
    a transferencia. Use quando o cliente pedir para falar com outro setor.
    Destinos disponiveis: use listar_destinos_transferencia para ver.
    """
    tel = auth.requester(telefone_solicitante)
    if not tel:
        return auth.NEGADO_SEM_SOLICITANTE
    d = db.get_destino_transferencia(destino.strip().lower())
    if not d:
        return {"erro": f"Destino '{destino}' nao encontrado. Destinos disponiveis: consulte listar_destinos_transferencia."}
    tel_destino = d.telefone or ""
    return {
        "ok": True,
        "destino": d.nome,
        "mensagem": f"Contato: {tel_destino}",
        "telefone_contato": tel_destino,
    }


@mcp.tool()
def listar_destinos_transferencia(telefone_solicitante: str | None = None) -> list[dict]:
    """Lista os destinos disponiveis para transferencia de atendimento."""
    return [
        {
            "nome": d.nome,
            "telefone": d.telefone,
            "mensagem": f"Contato: {d.telefone}",
        }
        for d in db.listar_destinos_transferencia()
    ]


@mcp.tool()
def pausar_bot(telefone: str, pausar: bool = True, telefone_solicitante: str | None = None) -> dict:
    """[DONO] Silencia ou retoma o bot para um contato."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    alvo = normalizar(telefone) or (telefone or "").strip()
    if not alvo:
        return {"erro": "Informe o telefone do contato."}
    if mesmo_numero(alvo, db.get_config().telefone_dono):
        return {"erro": "O dono não pode ser pausado."}
    c = db.set_pausa_cliente(alvo, pausar)
    return {"ok": True, "telefone": c.telefone, "bot_pausado": c.bot_pausado}


@mcp.tool()
def criar_servico(nome: str, descricao: str, valor: float, duracao_min: int, telefone_solicitante: str | None = None) -> dict:
    """[DONO] Cria um novo serviço."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    s = db.criar_servico(nome, descricao, valor, duracao_min)
    return {"ok": True, "servico": db.como_dict(s)}


@mcp.tool()
def editar_servico(servico_id: int, nome: str | None = None, descricao: str | None = None, valor: float | None = None, duracao_min: int | None = None, ativo: bool | None = None, telefone_solicitante: str | None = None) -> dict:
    """[DONO] Edita um serviço."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    s = db.editar_servico(servico_id, nome=nome, descricao=descricao, valor=valor, duracao_min=duracao_min, ativo=ativo)
    if not s:
        return {"erro": "Serviço não encontrado."}
    return {"ok": True, "servico": db.como_dict(s)}


@mcp.tool()
def ver_agenda_completa(telefone_solicitante: str | None = None) -> dict:
    """[DONO] Retorna todos os agendamentos ativos e bloqueios com vagas."""
    if not auth.eh_dono(telefone_solicitante):
        return auth.NEGADO_DONO
    ags = []
    for a in db.listar_agendamentos():
        d = db.como_dict(a)
        if a.vaga_id:
            v = db.get_vaga(a.vaga_id)
            d["vaga_nome"] = v.nome if v else ""
        ags.append(d)
    return {"agendamentos": ags, "bloqueios": [db.como_dict(b) for b in db.listar_bloqueios()]}
