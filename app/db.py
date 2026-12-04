"""Persistência real em SQLite via SQLModel.

Mantém as MESMAS assinaturas de função do esqueleto mockado — as tools e o
painel não precisam saber que houve troca de backend.

Concorrência: `criar_agendamento`/`reagendar_agendamento` rodam o par
"checar conflito + gravar" sob um `Lock` de processo. SQLite serializa
escritas por natureza; o lock fecha a janela de corrida entre o SELECT de
conflito e o INSERT dentro do mesmo processo (instância única).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from threading import Lock
from typing import Optional
from zoneinfo import ZoneInfo

from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import settings
from .phone import mesmo_numero, normalizar

# Status que mantêm o agendamento válido (ocupa vaga, aparece no painel e na
# consulta do cliente). "confirmado" é o "ativo" depois de confirmado pelo
# painel — tudo que filtrava só por "ativo" perdia esses agendamentos.
STATUS_VIGENTES = ("ativo", "confirmado")

# Regra comercial fixa: a oficina não atende aos sábados, mesmo que alguém
# tenha cadastrado intervalos nesse dia pela grade do painel.
DIA_FECHADO_SABADO = 5  # datetime.weekday(): segunda=0 ... sábado=5

# Feriados nacionais civis/religiosos previstos em lei. Feriados estaduais,
# municipais e pontos facultativos continuam sendo cadastrados no painel.
FERIADOS_NACIONAIS_FIXOS = {
    (1, 1): "Confraternização Universal",
    (4, 21): "Tiradentes",
    (5, 1): "Dia Mundial do Trabalho",
    (9, 7): "Independência do Brasil",
    (10, 12): "Nossa Senhora Aparecida",
    (11, 2): "Finados",
    (11, 15): "Proclamação da República",
    (11, 20): "Dia Nacional de Zumbi e da Consciência Negra",
    (12, 25): "Natal",
}


def feriado_nacional(dia: date) -> str:
    """Nome do feriado nacional em `dia`, ou string vazia quando não há."""
    return FERIADOS_NACIONAIS_FIXOS.get((dia.month, dia.day), "")


def agendamento_em_vigencia(agendamento: "Agendamento", agora: datetime | None = None) -> bool:
    """Indica se um agendamento ainda deve ser considerado pela IA.

    O histórico continua preservado e disponível para o painel. Para o fluxo
    conversacional, porém, uma reserva de um dia anterior não é mais um
    atendimento ativo, mesmo que o status não tenha sido atualizado pela
    equipe depois da execução do serviço.
    """
    if agendamento.status not in STATUS_VIGENTES:
        return False
    try:
        dia = date.fromisoformat((agendamento.inicio or "")[:10])
    except ValueError:
        return False
    if agora is None:
        agora = _agora_local_db()
    return dia >= agora.date()

# ---------------------------------------------------------------------------
# Modelos (tabelas)
# ---------------------------------------------------------------------------


class Config(SQLModel, table=True):
    # Nota de migração: bancos antigos têm colunas órfãs (`instrucoes_gerais`,
    # `abertura`, `fechamento`, `duracao_slot_min` — funcionamento migrou para
    # a tabela HorarioFuncionamento; slot nunca foi lido). SQLite ignora
    # colunas fora do modelo — sem migração.
    id: int = Field(default=1, primary_key=True)
    telefone_dono: str = settings.owner_phone
    fuso: str = settings.timezone
    avisar_dono: bool = True  # aviso no WhatsApp do dono a cada ação do bot


class HorarioFuncionamento(SQLModel, table=True):
    """Intervalo de atendimento de um dia da semana (0=segunda … 6=domingo).

    Várias linhas por dia = vários intervalos (ex.: manhã e tarde).
    Dia sem linha nenhuma = fechado. Tabela vazia = tudo fechado (estado
    legítimo via "Apagar tudo" no painel — por isso o seed do padrão só
    acontece quando a tabela é criada, nunca quando está vazia).
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    dia_semana: int  # 0=segunda … 6=domingo (convenção do datetime.weekday())
    inicio: str  # "HH:MM"
    fim: str  # "HH:MM"


class Prompt(SQLModel, table=True):
    """Partes do system prompt do agente editadas pelo painel.

    Chaves usadas: "geral" (instrução principal), "mcp_dono" e "mcp_cliente"
    (bloco de ferramentas — uma versão por perfil de remetente). A chave antiga
    "mcp" (bloco único) foi aposentada: `_migrar_prompts` copia um eventual
    texto customizado dela para as duas novas na primeira subida. Fonte de
    verdade do painel — o agente lê daqui a cada mensagem (app/agente.py),
    então salvar aplica na hora. Tabela separada da Config: ambientes antigos
    ganham a tabela nova no create_all sem precisar de migração de coluna.
    """

    chave: str = Field(primary_key=True)
    texto: str


class ProvedorIA(SQLModel, table=True):
    """Config de provedor de IA por uso (texto / audio / imagem).

    Substitui as credenciais que viviam no n8n. A chave fica no SQLite local
    (stack 127.0.0.1); nenhuma rota do painel devolve a chave de volta.
    """

    alvo: str = Field(primary_key=True)  # "texto" | "audio" | "imagem"
    api_key: str
    base_url: str
    modelo: str = ""
    atualizado_em: str = ""


class Conversa(SQLModel, table=True):
    """Histórico de conversa do agente por contato (remoteJid normalizado).

    `historico` é o JSON serializado das mensagens do pydantic-ai
    (ModelMessagesTypeAdapter), já aparado na janela — tamanho limitado.
    """

    telefone: str = Field(primary_key=True)
    historico: str
    atualizado_em: str = ""


class Cliente(SQLModel, table=True):
    """Contato que já apareceu no WhatsApp do bot (telefone E.164 como PK).

    Criada sob demanda: upsert no pipeline do webhook (aproveita o pushName
    para o nome) e ao pausar pelo painel. Nasce só com nome + estado de pausa,
    mas vai crescer (ficha de cadastro, memória por cliente) — por isso os
    acessos passam pelos helpers get/upsert. Tabela nova: o create_all cobre,
    sem ALTER. A chave é o E.164 normalizado; a memória (Conversa) continua
    indexada pelo remoteJid bruto — `resolver_chave_conversa` faz a ponte.
    """

    telefone: str = Field(primary_key=True)  # E.164 normalizado
    nome: str = ""
    bot_pausado: bool = False


class Servico(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nome: str
    descricao: str
    valor: float
    duracao_min: int
    ativo: bool = True


class Bloqueio(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    data: str  # "YYYY-MM-DD"
    data_fim: Optional[str] = None  # "YYYY-MM-DD" ou None p/ um dia só
    inicio: Optional[str] = None  # "HH:MM" ou None para o dia inteiro
    fim: Optional[str] = None
    motivo: str = ""


class Tarefa(SQLModel, table=True):
    """Fila persistente de ações proativas do bot (worker em app/tarefas.py).

    Qualquer feature que precise do bot iniciando conversa agenda uma linha
    aqui; o worker do lifespan consome respeitando janela de cortesia, rate
    limit e debounce ativo do contato. `telefone_alvo` em formato livre
    (E.164 ou jid) — o worker resolve a chave de memória do contato.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    tipo: str  # "contatar_cliente" (remanejo de dia / aviso de ação do dono)
    telefone_alvo: str
    payload: str = "{}"  # JSON com os dados do tipo
    status: str = "pendente"  # pendente | executando | concluida | falhou
    agendado_para: str  # ISO local "YYYY-MM-DDTHH:MM" (fuso da Config)
    tentativas: int = 0
    criado_em: str = ""
    resultado: str = ""  # última resposta enviada ou erro


class Usuario(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nome: str
    email: str = Field(unique=True)
    senha_hash: str
    telefone: str = ""
    papel: str = "atendente"  # admin | atendente | mecanico
    avatar_url: str = ""
    ativo: bool = True
    criado_em: str = ""
    ultimo_login: str = ""


class InstanciaWhatsApp(SQLModel, table=True):
    """Múltiplas instâncias Evolution conectadas simultaneamente."""
    id: Optional[int] = Field(default=None, primary_key=True)
    nome: str  # nome da instância na Evolution
    numero: str = ""  # E.164
    numero_fmt: str = ""  # formatado para exibição
    provedor: str = "evolution"
    ativo: bool = True
    usuario_id: Optional[int] = None  # atendente designado
    ultima_conexao: str = ""
    criado_em: str = ""


class Vaga(SQLModel, table=True):
    """Vagas/boxes de atendimento (ex.: Box 1, Box 2, …)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    nome: str
    descricao: str = ""
    ativo: bool = True
    ordem: int = 0


class TransferenciaDestino(SQLModel, table=True):
    """Destinos para transferencia de atendimento (ex.: financeiro, suporte)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    nome: str  # identificador usado pelo agente: "financeiro"
    instancia_id: Optional[int] = None  # qual instancia WhatsApp recebe
    telefone: str = ""  # numero alternativo se nao tiver instancia
    mensagem: str = "{cliente}, voce foi transferido para o {nome}. Em breve alguem do setor vai te chamar."
    ativo: bool = True


class LembreteConfig(SQLModel, table=True):
    """Configuração de lembretes automáticos de confirmação (dois estágios)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    ativo: bool = True

    # Aviso único: sempre no dia anterior à data agendada.
    horas_antes: int = 24
    mensagem: str = (
        "Ola {nome}! So passando para lembrar do nosso agendamento para amanha. "
        "Ate la! Tenha um excelente dia."
    )

    # Segundo estágio fica desativado por padrão: o fluxo comercial envia
    # somente o aviso de D-2 (ex.: 48h antes), nunca um segundo aviso em D-1.
    horas_antes2: int = 24
    mensagem2: str = (
        "Ola {nome}! Passando para confirmar seu horario de amanha as {hora} para {servico}. "
        "Para adiantar seu cadastro, poderia me informar seu Nome Completo, CPF e Telefone? "
        "Fico no aguardo!"
    )
    ativo2: bool = False

    confirmar_automatically: bool = True  # confirma se responder "sim"
    cancelar_se_nao_confirmar: bool = False  # cancela se não responder em X horas
    timeout_horas: int = 6


class AdsDisparo(SQLModel, table=True):
    """Registro local das solicitações enviadas ao workflow de Ads do n8n."""
    id: Optional[int] = Field(default=None, primary_key=True)
    tipo: str = "promocao"  # promocao | briefing | aprovacao | ativacao
    nome: str = ""
    produto: str = ""
    status: str = "enfileirado"  # enfileirado | erro (recebido pelo n8n)
    contatos_total: int = 0
    contatos_json: str = "[]"
    payload_json: str = "{}"
    resposta: str = ""
    criado_em: str = ""
    external_id: str = ""
    etapa: str = "recebido"
    copy_json: str = "{}"
    image_b64: str = ""
    meta_json: str = "{}"
    atualizado_em: str = ""


class Agendamento(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    # Vínculo com o catálogo (Servico). Pode ser None quando o serviço foi
    # digitado livre pelo painel — o nome fica em `servico_nome`.
    servico_id: Optional[int] = None
    servico_nome: str = ""
    # Sintoma/problema descrito pelo cliente. O agendamento pode ser feito só
    # pelo sintoma, sem serviço escolhido — o `servico_id` é anulável.
    descricao: str = ""
    telefone_cliente: str
    nome_cliente: str
    inicio: str  # ISO "YYYY-MM-DDTHH:MM"
    fim: str
    status: str = "ativo"  # ativo | cancelado | confirmado | remarcado
    observacoes: str = ""  # campo livre, opcional
    # Novos campos p/ multi-vaga + multi-instância + multi-usuário
    vaga_id: Optional[int] = None
    veiculo: str = ""
    placa: str = ""
    modelo: str = ""
    ano: str = ""
    usuario_id: Optional[int] = None  # quem criou/está atendendo
    instancia_id: Optional[int] = None  # qual WhatsApp recebeu
    lembretes_enviados: int = 0
    ultimo_lembrete: str = ""
    confirmado_em: str = ""
    origem: str = "bot"  # bot | painel | api
    # 1 = um lembrete de confirmação foi enviado e ainda não houve resposta
    # (o agente deve tratar "sim/confirmo/ok" como CONFIRMAÇÃO, não novo atendimento).
    aguardando_confirmacao: int = 0
    # Reserva atômica do worker para impedir envio duplicado em múltiplos
    # processos/instâncias. A reserva expira para permitir recuperação após crash.
    lembrete_em_processamento: int = 0
    lembrete_processamento_em: str = ""


# ---------------------------------------------------------------------------
# Engine + sessão
# ---------------------------------------------------------------------------

engine = create_engine(
    f"sqlite:///{settings.db_path}",
    connect_args={"check_same_thread": False},
)

# Serializa o par checar-conflito + gravar.
_lock = Lock()


def _session() -> Session:
    # expire_on_commit=False: objetos seguem legíveis após o commit/close.
    return Session(engine, expire_on_commit=False)


def init_db() -> None:
    # Seed do funcionamento: só quando a tabela ainda não existe (primeiro
    # boot ou upgrade). Tabela vazia ≠ tabela nova — "Apagar tudo" no painel
    # esvazia de propósito e não pode ser revertido por um restart.
    with engine.connect() as conn:
        tinha_horarios = bool(
            conn.exec_driver_sql("PRAGMA table_info(horariofuncionamento)").fetchall()
        )
    SQLModel.metadata.create_all(engine)
    _migrar()
    _migrar_prompts()
    with _session() as s:
        if s.get(Config, 1) is None:
            s.add(Config(id=1))
            s.commit()
    if not tinha_horarios:
        restaurar_horarios_padrao()
    # Destinos oficiais de atendimento. O seed é idempotente e não sobrescreve
    # alterações feitas pelo estabelecimento no painel.
    destinos_padrao = (
        ("financeiro", "5544888574708", "Revize Financeiro"),
        ("patio_oficina", "5544888335636", "Revize Pátio Oficina"),
        ("borracharia", "5544988327434", "Borracharia"),
        ("borracharia_2", "5544988080506", "Borracharia — segundo contato"),
    )
    with _session() as s:
        destinos = {d.nome for d in s.exec(select(TransferenciaDestino)).all()}
        for nome, telefone, _descricao in destinos_padrao:
            if nome not in destinos:
                s.add(TransferenciaDestino(
                    nome=nome,
                    telefone=telefone,
                    mensagem=(
                        f"Contato: {telefone}"
                    ),
                ))
        s.commit()
    # Seed do admin: se não há nenhum usuário, cria admin com LOGIN/SENHA do .env
    with _session() as s:
        if not s.exec(select(Usuario)).first():
            import hashlib, os
            _salt = os.getenv("PASSWORD_SALT", "myautoatend2024")
            _hash = hashlib.sha256(f"{_salt}:{settings.admin_pass}".encode()).hexdigest()
            criar_usuario(
                nome="Administrador",
                email=settings.admin_user,
                senha_hash=_hash,
                papel="admin",
                telefone=settings.owner_phone,
            )
    # Funde conversas que nasceram duplicadas pelo sufixo de dispositivo do JID
    # (ver phone.normalizar). Import tardio: agente importa db.
    try:
        from .agente import reconciliar_conversas

        reconciliar_conversas()
    except Exception as e:
        import logging

        logging.getLogger("app").warning("Falha ao reconciliar conversas: %s", e)


def _migrar() -> None:
    """Colunas adicionadas após a criação da tabela — o create_all não altera
    tabela existente, então o ALTER é manual."""
    with engine.connect() as conn:
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(bloqueio)")}
        if cols and "data_fim" not in cols:
            conn.exec_driver_sql("ALTER TABLE bloqueio ADD COLUMN data_fim VARCHAR")
            conn.commit()
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(agendamento)")}
        if cols:
            for col, tipo in [
                ("observacoes", "VARCHAR NOT NULL DEFAULT ''"),
                ("vaga_id", "INTEGER"),
                ("veiculo", "VARCHAR NOT NULL DEFAULT ''"),
                ("placa", "VARCHAR NOT NULL DEFAULT ''"),
                ("modelo", "VARCHAR NOT NULL DEFAULT ''"),
                ("ano", "VARCHAR NOT NULL DEFAULT ''"),
                ("usuario_id", "INTEGER"),
                ("instancia_id", "INTEGER"),
                ("lembretes_enviados", "INTEGER NOT NULL DEFAULT 0"),
                ("ultimo_lembrete", "VARCHAR NOT NULL DEFAULT ''"),
                ("confirmado_em", "VARCHAR NOT NULL DEFAULT ''"),
                ("origem", "VARCHAR NOT NULL DEFAULT 'bot'"),
                ("aguardando_confirmacao", "INTEGER NOT NULL DEFAULT 0"),
                ("lembrete_em_processamento", "INTEGER NOT NULL DEFAULT 0"),
                ("lembrete_processamento_em", "VARCHAR NOT NULL DEFAULT ''"),
                ("servico_nome", "VARCHAR NOT NULL DEFAULT ''"),
                ("descricao", "VARCHAR NOT NULL DEFAULT ''"),
            ]:
                if col not in cols:
                    conn.exec_driver_sql(
                        f"ALTER TABLE agendamento ADD COLUMN {col} {tipo}"
                    )
            conn.commit()
            # `servico_id` era NOT NULL e passou a ser opcional: SQLite não solta
            # a restrição via ALTER, então recria a tabela (transação atômica).
            _migrar_servico_id_anulavel(conn)
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(config)")}
        if cols and "avisar_dono" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE config ADD COLUMN avisar_dono BOOLEAN NOT NULL DEFAULT 1"
            )
            conn.commit()
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(lembreteconfig)")}
        if cols:
            for col, tipo in [
                ("horas_antes2", "INTEGER NOT NULL DEFAULT 24"),
                ("mensagem2", "VARCHAR NOT NULL DEFAULT ''"),
                ("ativo2", "BOOLEAN NOT NULL DEFAULT 1"),
            ]:
                if col not in cols:
                    conn.exec_driver_sql(
                        f"ALTER TABLE lembreteconfig ADD COLUMN {col} {tipo}"
                    )
            conn.commit()
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(adsdisparo)")}
        if cols:
            for col, tipo in [
                ("external_id", "VARCHAR NOT NULL DEFAULT ''"),
                ("etapa", "VARCHAR NOT NULL DEFAULT 'recebido'"),
                ("copy_json", "VARCHAR NOT NULL DEFAULT '{}'"),
                ("image_b64", "VARCHAR NOT NULL DEFAULT ''"),
                ("meta_json", "VARCHAR NOT NULL DEFAULT '{}'"),
                ("atualizado_em", "VARCHAR NOT NULL DEFAULT ''"),
            ]:
                if col not in cols:
                    conn.exec_driver_sql(f"ALTER TABLE adsdisparo ADD COLUMN {col} {tipo}")
            conn.commit()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def get_config() -> Config:
    with _session() as s:
        return s.get(Config, 1)


def update_config(**campos) -> Config:
    with _lock, _session() as s:
        cfg = s.get(Config, 1)
        for k, v in campos.items():
            if v is not None and hasattr(cfg, k):
                setattr(cfg, k, v)
        s.add(cfg)
        s.commit()
        return cfg


# ---------------------------------------------------------------------------
# Horários de funcionamento (grade semanal de atendimento)
# ---------------------------------------------------------------------------

# Padrão: segunda a sexta, 08:00–12:00 e 13:30–18:00.
HORARIOS_PADRAO: list[tuple[int, str, str]] = [
    (dia, inicio, fim)
    for dia in range(5)
    for inicio, fim in (("08:00", "12:00"), ("13:30", "18:00"))
]


def listar_horarios() -> list[HorarioFuncionamento]:
    with _session() as s:
        stmt = select(HorarioFuncionamento).order_by(
            HorarioFuncionamento.dia_semana, HorarioFuncionamento.inicio
        )
        return list(s.exec(stmt).all())


def horarios_do_dia(dia_semana: int) -> list[HorarioFuncionamento]:
    with _session() as s:
        stmt = (
            select(HorarioFuncionamento)
            .where(HorarioFuncionamento.dia_semana == dia_semana)
            .order_by(HorarioFuncionamento.inicio)
        )
        return list(s.exec(stmt).all())


def substituir_horarios(intervalos: list[tuple[int, str, str]]) -> None:
    """Troca a grade inteira (apaga tudo + grava) numa única transação."""
    with _lock, _session() as s:
        for h in s.exec(select(HorarioFuncionamento)).all():
            s.delete(h)
        for dia, inicio, fim in intervalos:
            s.add(HorarioFuncionamento(dia_semana=dia, inicio=inicio, fim=fim))
        s.commit()


def restaurar_horarios_padrao() -> None:
    substituir_horarios(HORARIOS_PADRAO)


def limpar_horarios() -> None:
    substituir_horarios([])


def dentro_do_funcionamento(inicio: datetime, fim: datetime) -> bool:
    """True se [inicio, fim] cabe inteiro num intervalo de funcionamento do dia."""
    dia = inicio.date()
    if dia.weekday() == DIA_FECHADO_SABADO:
        return False
    for h in horarios_do_dia(dia.weekday()):
        h_ini = datetime.fromisoformat(f"{dia}T{h.inicio}")
        h_fim = datetime.fromisoformat(f"{dia}T{h.fim}")
        if inicio >= h_ini and fim <= h_fim:
            return True
    return False


def _agora_local_db() -> datetime:
    """`datetime` local (naive) no fuso da Config — mesma convenção de tools._agora_local."""
    cfg = get_config()
    try:
        tz = ZoneInfo(cfg.fuso)
    except Exception:
        tz = ZoneInfo("America/Sao_Paulo")
    return datetime.now(tz).replace(tzinfo=None)


def pode_agendar_no_dia(dia: date, agora: datetime | None = None) -> bool:
    """True se `dia` ainda é uma data válida para um NOVO agendamento.

    Regra de expediente (camada de defesa do backend, independente da IA):
      - o dia precisa ter horário de funcionamento cadastrado;
      - para HOJE, o expediente precisa estar EM CURSO: se a hora atual já
        passou do encerramento do último intervalo do dia, hoje NÃO pode mais
        receber agendamento novo — o próximo dia disponível precisa ser
        consultado nas ferramentas, nunca inventado.

    Bloqueios (fechar_data) NÃO entram aqui — quem precisa deles usa
    `dia_bloqueado`. `agora` sem fuso é tratado como local no fuso da Config
    (mesma convenção do restante do sistema).
    """
    if dia.weekday() == DIA_FECHADO_SABADO:
        return False
    if feriado_nacional(dia):
        return False
    if agora is None:
        agora = _agora_local_db()
    else:
        agora = agora.replace(tzinfo=None)
    intervalos = horarios_do_dia(dia.weekday())
    if not intervalos:
        return False
    if agora.date() == dia:
        ultimo = intervalos[-1]
        encerramento = datetime.fromisoformat(f"{dia}T{ultimo.fim}")
        if agora >= encerramento:
            return False
    return True


# ---------------------------------------------------------------------------
# Prompts do agente (system prompt editado pelo painel)
# ---------------------------------------------------------------------------


def get_prompt(chave: str) -> str | None:
    with _session() as s:
        p = s.get(Prompt, chave)
        return p.texto if p else None


def set_prompt(chave: str, texto: str) -> None:
    with _lock, _session() as s:
        p = s.get(Prompt, chave)
        if p:
            p.texto = texto
        else:
            p = Prompt(chave=chave, texto=texto)
        s.add(p)
        s.commit()


def _migrar_servico_id_anulavel(conn) -> None:
    """Torna `servico_id` da tabela agendamento opcional em DBs antigos.

    SQLite não remove NOT NULL via ALTER; a tabela é recriada copiando as
    colunas existentes (dinamicamente, para não perder nada) e os dados,
    tudo na mesma transação.
    """
    linhas = conn.exec_driver_sql("PRAGMA table_info(agendamento)").fetchall()
    if not linhas:
        return
    if any(r[1] == "servico_id" and not r[3] for r in linhas):
        return  # já anulável (schema novo)
    defs = []
    colunas = []
    for _cid, nome, tipo, notnull, dflt, pk in linhas:
        colunas.append(nome)
        if nome == "id":
            defs.append("id INTEGER PRIMARY KEY")
            continue
        if nome == "servico_id":
            defs.append("servico_id INTEGER")  # sem NOT NULL
            continue
        partes = [nome, tipo]
        if notnull:
            partes.append("NOT NULL")
        if dflt is not None:
            partes.append(f"DEFAULT {dflt}")
        defs.append(" ".join(partes))
    col_lista = ", ".join(colunas)
    conn.exec_driver_sql("DROP TABLE IF EXISTS agendamento_novo")
    conn.exec_driver_sql(
        f"CREATE TABLE agendamento_novo ({', '.join(defs)})"
    )
    conn.exec_driver_sql(
        f"INSERT INTO agendamento_novo ({col_lista}) SELECT {col_lista} FROM agendamento"
    )
    conn.exec_driver_sql("DROP TABLE agendamento")
    conn.exec_driver_sql("ALTER TABLE agendamento_novo RENAME TO agendamento")
    conn.commit()


def _migrar_prompts() -> None:
    """Migração suave da chave `mcp` (bloco único) → `mcp_dono` + `mcp_cliente`.

    Roda só enquanto nenhuma das duas novas chaves existe. Se o dono tinha um
    texto customizado no `mcp` legado, semeia AMBAS com ele (uma vez) para não
    perder a personalização — cabe ao dono depois enxugar a versão do cliente
    no painel. Sem valor customizado, não cria linha: o agente usa os defaults
    de app/agente.py. A chave `mcp` deixa de ser lida."""
    if get_prompt("mcp_dono") is not None or get_prompt("mcp_cliente") is not None:
        return
    legado = get_prompt("mcp")
    if legado is None:
        return
    set_prompt("mcp_dono", legado)
    set_prompt("mcp_cliente", legado)


# ---------------------------------------------------------------------------
# Provedores de IA (config local — antes vivia nas credenciais do n8n)
# ---------------------------------------------------------------------------


def get_provedor_ia(alvo: str) -> ProvedorIA | None:
    with _session() as s:
        return s.get(ProvedorIA, alvo)


def set_provedor_ia(
    alvo: str,
    api_key: str | None = None,
    base_url: str | None = None,
    modelo: str | None = None,
) -> ProvedorIA:
    """Cria/atualiza só os campos passados (None = mantém)."""
    with _lock, _session() as s:
        p = s.get(ProvedorIA, alvo)
        if p is None:
            p = ProvedorIA(alvo=alvo, api_key="", base_url="")
        if api_key is not None:
            p.api_key = api_key
        if base_url is not None:
            p.base_url = base_url
        if modelo is not None:
            p.modelo = modelo
        p.atualizado_em = datetime.now().isoformat(timespec="seconds")
        s.add(p)
        s.commit()
        return p


# ---------------------------------------------------------------------------
# Tarefas (fila de ações proativas — consumida pelo worker de app/tarefas.py)
# ---------------------------------------------------------------------------


def criar_tarefa(
    tipo: str, telefone_alvo: str, payload: dict, agendado_para: str
) -> Tarefa:
    with _lock, _session() as s:
        t = Tarefa(
            tipo=tipo,
            telefone_alvo=telefone_alvo,
            payload=json.dumps(payload, ensure_ascii=False),
            agendado_para=agendado_para,
            criado_em=datetime.now().isoformat(timespec="seconds"),
        )
        s.add(t)
        s.commit()
        return t


def criar_aviso_cliente(
    ag: Agendamento,
    acao: str,
    agendado_para: str,
    inicio_anterior: str | None = None,
) -> Tarefa:
    """Enfileira aviso proativo da IA ao cliente sobre ação do dono/admin no
    agendamento — `acao` "reagendado" ou "cancelado" (instruções por ação em
    app/tarefas.py).

    Avisos pendentes do mesmo agendamento são substituídos: ao cliente só
    interessa o estado final. Reagendamento em cima de outro ainda não avisado
    herda o `inicio_anterior` do aviso substituído — o único horário que o
    cliente conhece.
    """
    payload: dict = {"agendamento_id": ag.id, "acao": acao}
    if inicio_anterior:
        payload["inicio_anterior"] = inicio_anterior
    for antigo in _obsoletar_avisos_pendentes(ag.id):
        if (
            acao == "reagendado"
            and antigo.get("acao") == "reagendado"
            and antigo.get("inicio_anterior")
        ):
            payload["inicio_anterior"] = antigo["inicio_anterior"]
            break
    return criar_tarefa("contatar_cliente", ag.telefone_cliente, payload, agendado_para)


def _obsoletar_avisos_pendentes(agendamento_id: int) -> list[dict]:
    """Conclui os `contatar_cliente` pendentes do agendamento; retorna os
    payloads substituídos na ordem de criação."""
    with _lock, _session() as s:
        stmt = (
            select(Tarefa)
            .where(Tarefa.tipo == "contatar_cliente", Tarefa.status == "pendente")
            .order_by(Tarefa.id)
        )
        substituidos: list[dict] = []
        for t in s.exec(stmt):
            payload = json.loads(t.payload or "{}")
            if payload.get("agendamento_id") != agendamento_id:
                continue
            t.status = "concluida"
            t.resultado = "Substituída por aviso mais recente."
            s.add(t)
            substituidos.append(payload)
        s.commit()
        return substituidos


def tarefas_vencidas(agora: str) -> list[Tarefa]:
    """Pendentes com hora de disparo alcançada, na ordem de criação."""
    with _session() as s:
        stmt = (
            select(Tarefa)
            .where(Tarefa.status == "pendente", Tarefa.agendado_para <= agora)
            .order_by(Tarefa.id)
        )
        return list(s.exec(stmt).all())


def atualizar_tarefa(tarefa_id: int, **campos) -> None:
    with _lock, _session() as s:
        t = s.get(Tarefa, tarefa_id)
        if not t:
            return
        for k, v in campos.items():
            if hasattr(t, k):
                setattr(t, k, v)
        s.add(t)
        s.commit()


def resetar_tarefas_executando() -> int:
    """Volta `executando` → `pendente` (retomada após crash/restart).
    Pode causar um reenvio — aceitável, tentativas são limitadas."""
    with _lock, _session() as s:
        presas = s.exec(select(Tarefa).where(Tarefa.status == "executando")).all()
        for t in presas:
            t.status = "pendente"
            s.add(t)
        s.commit()
        return len(presas)


def listar_tarefas_painel(limite_falhadas: int = 20) -> list[Tarefa]:
    """Fila visível no painel: todas pendente/executando + as últimas N falhadas.
    Concluídas e canceladas ficam de fora. Ordem: ativas por `agendado_para`
    (próxima a disparar primeiro), falhadas por id desc (mais recente no topo)."""
    with _session() as s:
        ativas = list(
            s.exec(
                select(Tarefa)
                .where(Tarefa.status.in_(["pendente", "executando"]))
                .order_by(Tarefa.agendado_para, Tarefa.id)
            ).all()
        )
        falhadas = list(
            s.exec(
                select(Tarefa)
                .where(Tarefa.status == "falhou")
                .order_by(Tarefa.id.desc())
                .limit(limite_falhadas)
            ).all()
        )
        return ativas + falhadas


def cancelar_tarefa(tarefa_id: int) -> bool:
    """Remove uma tarefa da fila (marca `cancelada`). Só pendente — `executando`
    está em voo e `tarefas_vencidas` só pega `pendente`, então o worker ignora."""
    with _lock, _session() as s:
        t = s.get(Tarefa, tarefa_id)
        if not t or t.status != "pendente":
            return False
        t.status = "cancelada"
        s.add(t)
        s.commit()
    return True


def chaves_conversas() -> list[str]:
    """Chaves (remoteJid) com memória existente — p/ o worker reusar a chave
    do contato em vez de inventar outra (nono dígito muda o jid)."""
    with _session() as s:
        return [c.telefone for c in s.exec(select(Conversa)).all()]


# ---------------------------------------------------------------------------
# Conversas do agente (memória por contato)
# ---------------------------------------------------------------------------


def get_conversa(telefone: str) -> str | None:
    with _session() as s:
        c = s.get(Conversa, telefone)
        return c.historico if c else None


def set_conversa(telefone: str, historico: str) -> None:
    with _lock, _session() as s:
        c = s.get(Conversa, telefone)
        if c:
            c.historico = historico
        else:
            c = Conversa(telefone=telefone, historico=historico)
        c.atualizado_em = datetime.now().isoformat(timespec="seconds")
        s.add(c)
        s.commit()


def apagar_conversa(telefone: str) -> None:
    with _lock, _session() as s:
        c = s.get(Conversa, telefone)
        if c:
            s.delete(c)
            s.commit()


def listar_conversas() -> list[Conversa]:
    """Todas as conversas com memória (fonte da lista de conversas do painel)."""
    with _session() as s:
        return list(s.exec(select(Conversa)).all())


def resolver_chave_conversa(telefone: str) -> str:
    """remoteJid da memória de um contato a partir de um telefone qualquer.

    Reusa a chave existente se o número bater (o jid real pode diferir do
    E.164 pelo nono dígito, e inventar outra chave racharia o histórico);
    sem conversa ainda, constrói o jid a partir dos dígitos.
    """
    for chave in chaves_conversas():
        if mesmo_numero(chave, telefone):
            return chave
    # Só os dígitos, sem o domínio e SEM o id de dispositivo: um JID
    # `…:12@s.whatsapp.net` viraria `…112@s.whatsapp.net`, outra chave para o
    # mesmo contato — e o histórico do webhook e o do painel não se encontrariam.
    from .phone import normalizar

    digitos = (normalizar(telefone) or re.sub(r"\D", "", telefone or "")).lstrip("+")
    return f"{digitos}@s.whatsapp.net"


# ---------------------------------------------------------------------------
# Clientes (contatos conhecidos: nome + pausa do bot — cresce depois)
# ---------------------------------------------------------------------------


def get_cliente(telefone: str) -> Cliente | None:
    """Contato pelo telefone (normalizado para E.164). None se nunca falou."""
    with _session() as s:
        return s.get(Cliente, normalizar(telefone) or telefone)


def listar_clientes() -> list[Cliente]:
    with _session() as s:
        return list(s.exec(select(Cliente)).all())


def upsert_cliente(telefone: str, nome: str | None = None) -> Cliente:
    """Cria ou atualiza um contato. `nome` só sobrescreve quando vem
    preenchido — um pushName vazio não apaga o nome já salvo."""
    chave = normalizar(telefone) or telefone
    with _lock, _session() as s:
        c = s.get(Cliente, chave)
        if c is None:
            c = Cliente(telefone=chave)
        if nome and nome.strip():
            c.nome = nome.strip()
        s.add(c)
        s.commit()
        return c


def set_pausa_cliente(telefone: str, pausado: bool) -> Cliente:
    """Liga/desliga a pausa do bot para um contato (upsert)."""
    chave = normalizar(telefone) or telefone
    with _lock, _session() as s:
        c = s.get(Cliente, chave)
        if c is None:
            c = Cliente(telefone=chave)
        c.bot_pausado = pausado
        s.add(c)
        s.commit()
        return c


def cliente_pausado(telefone: str) -> bool:
    """True se o bot está pausado para este contato."""
    c = get_cliente(telefone)
    return bool(c and c.bot_pausado)


def criar_ads_disparo(**campos) -> AdsDisparo:
    with _lock, _session() as s:
        item = AdsDisparo(**campos)
        s.add(item)
        s.commit()
        return item


def listar_ads_disparos(limite: int = 50) -> list[AdsDisparo]:
    with _session() as s:
        stmt = select(AdsDisparo).order_by(AdsDisparo.id.desc()).limit(limite)
        return list(s.exec(stmt).all())


def atualizar_ads_disparo(external_id: str, **campos) -> AdsDisparo | None:
    with _lock, _session() as s:
        stmt = select(AdsDisparo).where(AdsDisparo.external_id == external_id)
        item = s.exec(stmt).first()
        if not item:
            return None
        for chave, valor in campos.items():
            if hasattr(item, chave):
                setattr(item, chave, valor)
        s.add(item)
        s.commit()
        return item


# ---------------------------------------------------------------------------
# Serviços
# ---------------------------------------------------------------------------


def listar_servicos_ativos() -> list[Servico]:
    with _session() as s:
        return list(s.exec(select(Servico).where(Servico.ativo == True)).all())  # noqa: E712


def listar_todos_servicos() -> list[Servico]:
    with _session() as s:
        return list(s.exec(select(Servico)).all())


def get_servico(servico_id: int) -> Servico | None:
    with _session() as s:
        return s.get(Servico, servico_id)


def criar_servico(nome: str, descricao: str, valor: float, duracao_min: int) -> Servico:
    with _lock, _session() as s:
        novo = Servico(nome=nome, descricao=descricao, valor=valor, duracao_min=duracao_min)
        s.add(novo)
        s.commit()
        return novo


def editar_servico(servico_id: int, **campos) -> Servico | None:
    with _lock, _session() as s:
        srv = s.get(Servico, servico_id)
        if not srv:
            return None
        for k, v in campos.items():
            if v is not None and hasattr(srv, k):
                setattr(srv, k, v)
        s.add(srv)
        s.commit()
        return srv


def deletar_servico(servico_id: int) -> bool:
    with _lock, _session() as s:
        srv = s.get(Servico, servico_id)
        if not srv:
            return False
        s.delete(srv)
        s.commit()
    return True


# ---------------------------------------------------------------------------
# Bloqueios
# ---------------------------------------------------------------------------


def listar_bloqueios() -> list[Bloqueio]:
    with _session() as s:
        return list(s.exec(select(Bloqueio)).all())


def criar_bloqueio(
    data: str,
    inicio: str | None,
    fim: str | None,
    motivo: str = "",
    data_fim: str | None = None,
) -> Bloqueio:
    """`data_fim` (exclusivo p/ período) cobre todos os dias de data até data_fim."""
    with _lock, _session() as s:
        if data_fim == data:
            data_fim = None
        b = Bloqueio(data=data, data_fim=data_fim, inicio=inicio, fim=fim, motivo=motivo)
        s.add(b)
        s.commit()
        return b


def remover_bloqueio(bloqueio_id: int) -> bool:
    with _lock, _session() as s:
        b = s.get(Bloqueio, bloqueio_id)
        if not b:
            return False
        s.delete(b)
        s.commit()
    return True


def remover_bloqueio_por_data(data: str, data_fim: str | None = None) -> int:
    """Remove bloqueios que intersectam o período [data, data_fim].

    Um bloqueio de período é removido por inteiro (sem split): reabrir um dia
    no meio de férias reabre as férias todas — o chamador deve avisar isso.
    """
    ate = data_fim or data
    with _lock, _session() as s:
        achados = [
            b
            for b in s.exec(select(Bloqueio).where(Bloqueio.data <= ate)).all()
            if (b.data_fim or b.data) >= data
        ]
        for b in achados:
            s.delete(b)
        s.commit()
        return len(achados)


def dia_bloqueado(dia: date) -> bool:
    """True se `dia` está com bloqueio de DIA INTEIRO (fechar_data).

    Bloqueios parciais (bloquear_horario) não fecham o dia — o conflito de
    agenda continua sendo resolvido por `_conflita` no momento de criar.
    """
    d = dia.isoformat()
    with _session() as s:
        for b in s.exec(select(Bloqueio).where(Bloqueio.data <= d)).all():
            if (b.data_fim or b.data) < d:
                continue
            if b.inicio is None:
                return True
    return False


def motivo_dia_bloqueado(dia: date) -> str:
    """Retorna o motivo do primeiro fechamento de dia inteiro que cobre `dia`."""
    d = dia.isoformat()
    with _session() as s:
        for b in s.exec(select(Bloqueio).where(Bloqueio.data <= d)).all():
            if (b.data_fim or b.data) >= d and b.inicio is None:
                return b.motivo or "Dia fechado"
    return ""


# ---------------------------------------------------------------------------
# Agendamentos
# ---------------------------------------------------------------------------


def listar_agendamentos(apenas_ativos: bool = True) -> list[Agendamento]:
    with _session() as s:
        stmt = select(Agendamento)
        if apenas_ativos:
            stmt = stmt.where(Agendamento.status.in_(STATUS_VIGENTES))
        return list(s.exec(stmt).all())


def agendamentos_do_telefone(telefone: str) -> list[Agendamento]:
    with _session() as s:
        ativos = s.exec(select(Agendamento).where(Agendamento.status.in_(STATUS_VIGENTES))).all()
    return [a for a in ativos if mesmo_numero(a.telefone_cliente, telefone)]


def get_agendamento(agendamento_id: int) -> Agendamento | None:
    with _session() as s:
        return s.get(Agendamento, agendamento_id)


def _conflita(
    s: Session,
    inicio: str,
    fim: str,
    ignorar_id: int | None = None,
    ignorar_telefone: str | None = None,
) -> bool:
    """Checa sobreposição com agendamentos ativos e bloqueios (usa a sessão dada).

    Para vagas: retorna True se NÃO há vaga livre (todas ocupadas no período).
    `ignorar_telefone` desconsidera os agendamentos do PRÓPRIO solicitante na
    contagem — o dia que o cliente já tem reservado não "lota" para ele.
    """
    ini = datetime.fromisoformat(inicio)
    f = datetime.fromisoformat(fim)
    dia = ini.date().isoformat()

    for b in s.exec(select(Bloqueio).where(Bloqueio.data <= dia)).all():
        if (b.data_fim or b.data) < dia:
            continue
        if b.inicio is None:
            return True
        b_ini = datetime.fromisoformat(f"{dia}T{b.inicio}")
        b_fim = datetime.fromisoformat(f"{dia}T{b.fim}")
        if ini < b_fim and f > b_ini:
            return True

    # Conta quantas vagas existem
    vagas_ativas = s.exec(select(Vaga).where(Vaga.ativo == True)).all()
    total_vagas = len(vagas_ativas) or 1  # fallback p/ 1 se sem vaga configurada

    # Conta agendamentos ativos que sobrepõem o período
    contagem = 0
    for a in s.exec(select(Agendamento).where(Agendamento.status.in_(STATUS_VIGENTES))).all():
        if a.id == ignorar_id:
            continue
        if ignorar_telefone and mesmo_numero(a.telefone_cliente, ignorar_telefone):
            continue
        a_ini = datetime.fromisoformat(a.inicio)
        a_fim = datetime.fromisoformat(a.fim)
        if ini < a_fim and f > a_ini:
            contagem += 1
            if contagem >= total_vagas:
                return True
    return False


def horario_disponivel(
    inicio: str,
    fim: str,
    ignorar_id: int | None = None,
    ignorar_telefone: str | None = None,
) -> bool:
    with _session() as s:
        return not _conflita(s, inicio, fim, ignorar_id, ignorar_telefone)


def vaga_disponivel_auto(inicio: str, fim: str, ignorar_id: int | None = None) -> int | None:
    """Auto-atribui uma vaga livre. Retorna o vaga_id ou None se lotado."""
    with _session() as s:
        vagas = s.exec(select(Vaga).where(Vaga.ativo == True).order_by(Vaga.ordem)).all()
        if not vagas:
            return None
        ocupadas: set[int] = set()
        ini = datetime.fromisoformat(inicio)
        f = datetime.fromisoformat(fim)
        for a in s.exec(select(Agendamento).where(Agendamento.status.in_(STATUS_VIGENTES))).all():
            if a.id == ignorar_id or a.vaga_id is None:
                continue
            a_ini = datetime.fromisoformat(a.inicio)
            a_fim = datetime.fromisoformat(a.fim)
            if ini < a_fim and f > a_ini:
                ocupadas.add(a.vaga_id)
        for v in vagas:
            if v.id not in ocupadas:
                return v.id
    return None


def nome_servico(ag) -> str:
    """Nome exibível do serviço: texto livre digitado no painel ou catálogo."""
    if getattr(ag, "servico_nome", ""):
        return ag.servico_nome
    if getattr(ag, "servico_id", None):
        s = get_servico(ag.servico_id)
        if s:
            return s.nome
    return ""


def criar_agendamento(
    servico_id: int | None = None,
    telefone_cliente: str = "",
    nome_cliente: str = "",
    inicio: str = "",
    fim: str = "",
    observacoes: str = "",
    veiculo: str = "",
    placa: str = "",
    modelo: str = "",
    ano: str = "",
    servico_nome: str = "",
    descricao: str = "",
    usuario_id: int | None = None,
    instancia_id: int | None = None,
    origem: str = "bot",
) -> Agendamento | None:
    """Checa conflito (por vagas), auto-atribui vaga e grava."""
    with _lock, _session() as s:
        if _conflita(s, inicio, fim):
            return None
        vaga_id = vaga_disponivel_auto(inicio, fim)
        a = Agendamento(
            servico_id=servico_id,
            servico_nome=servico_nome,
            descricao=descricao.strip(),
            telefone_cliente=telefone_cliente,
            nome_cliente=nome_cliente,
            inicio=inicio,
            fim=fim,
            observacoes=observacoes.strip(),
            veiculo=veiculo,
            placa=placa,
            modelo=modelo,
            ano=ano,
            vaga_id=vaga_id,
            usuario_id=usuario_id,
            instancia_id=instancia_id,
            origem=origem,
        )
        s.add(a)
        s.commit()
        return a


def reagendar_agendamento(agendamento_id: int, novo_inicio: str, novo_fim: str) -> bool:
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or a.status not in STATUS_VIGENTES:
            return False
        if _conflita(s, novo_inicio, novo_fim, ignorar_id=agendamento_id):
            return False
        a.inicio = novo_inicio
        a.fim = novo_fim
        a.aguardando_confirmacao = 0  # lembrete anterior ficou obsoleto
        s.add(a)
        s.commit()
    return True


def cancelar_agendamento(agendamento_id: int) -> bool:
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or a.status not in STATUS_VIGENTES:
            return False
        a.status = "cancelado"
        a.aguardando_confirmacao = 0
        s.add(a)
        s.commit()
    return True


def atualizar_observacoes(agendamento_id: int, texto: str) -> Agendamento | None:
    """Acrescenta observações (sintomas, detalhes) a um agendamento ativo.

    Usada quando o cliente traz uma informação NOVA sobre um atendimento que
    já existe — em vez de criar outro agendamento, os detalhes ficam anexados
    ao atual para a equipe avaliar. Anexa (não sobrescreve) ao histórico.
    """
    texto = (texto or "").strip()
    if not texto:
        return None
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or a.status not in STATUS_VIGENTES:
            return None
        existente = (a.observacoes or "").strip()
        a.observacoes = f"{existente}\n{texto}".strip() if existente else texto
        s.add(a)
        s.commit()
        return a


def atualizar_dados_veiculo(
    agendamento_id: int,
    veiculo: str | None = None,
    placa: str | None = None,
    modelo: str | None = None,
    ano: str | None = None,
) -> Agendamento | None:
    """Atualiza os dados do veículo de um agendamento ativo (sem criar outro).

    Cliente informando "Onix 2012/2013", placa etc. de um atendimento que já
    existe vai para AQUI — nunca para um novo `agendar`.
    """
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or a.status not in STATUS_VIGENTES:
            return None
        if veiculo is not None:
            a.veiculo = (veiculo or "").strip()
        if placa is not None:
            a.placa = (placa or "").strip().upper()
        if modelo is not None:
            a.modelo = (modelo or "").strip()
        if ano is not None:
            a.ano = (ano or "").strip()
        s.add(a)
        s.commit()
        return a


def confirmar_agendamento(agendamento_id: int) -> bool:
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or a.status not in STATUS_VIGENTES:
            return False
        a.status = "confirmado"
        a.confirmado_em = datetime.now().isoformat(timespec="seconds")
        a.aguardando_confirmacao = 0
        s.add(a)
        s.commit()
    return True


# ---------------------------------------------------------------------------
# Usuários (multi-usuário)
# ---------------------------------------------------------------------------


def listar_usuarios() -> list[Usuario]:
    with _session() as s:
        return list(s.exec(select(Usuario)).all())


def get_usuario(usuario_id: int) -> Usuario | None:
    with _session() as s:
        return s.get(Usuario, usuario_id)


def get_usuario_por_email(email: str) -> Usuario | None:
    with _session() as s:
        return s.exec(select(Usuario).where(Usuario.email == email)).first()


def criar_usuario(nome: str, email: str, senha_hash: str, papel: str = "atendente", telefone: str = "") -> Usuario:
    with _lock, _session() as s:
        u = Usuario(
            nome=nome, email=email, senha_hash=senha_hash,
            papel=papel, telefone=telefone,
            criado_em=datetime.now().isoformat(timespec="seconds"),
        )
        s.add(u)
        s.commit()
        return u


def editar_usuario(usuario_id: int, **campos) -> Usuario | None:
    with _lock, _session() as s:
        u = s.get(Usuario, usuario_id)
        if not u:
            return None
        for k, v in campos.items():
            if v is not None and hasattr(u, k):
                setattr(u, k, v)
        s.add(u)
        s.commit()
        return u


# ---------------------------------------------------------------------------
# Instâncias WhatsApp (multi-instância)
# ---------------------------------------------------------------------------


def listar_instancias() -> list[InstanciaWhatsApp]:
    with _session() as s:
        return list(s.exec(select(InstanciaWhatsApp).order_by(InstanciaWhatsApp.nome)).all())


def get_instancia(instancia_id: int) -> InstanciaWhatsApp | None:
    with _session() as s:
        return s.get(InstanciaWhatsApp, instancia_id)


def get_instancia_por_nome(nome: str) -> InstanciaWhatsApp | None:
    with _session() as s:
        return s.exec(select(InstanciaWhatsApp).where(InstanciaWhatsApp.nome == nome)).first()


def instancias_do_usuario(usuario_id: int) -> list[InstanciaWhatsApp]:
    with _session() as s:
        return list(s.exec(select(InstanciaWhatsApp).where(InstanciaWhatsApp.usuario_id == usuario_id)).all())


def criar_instancia(nome: str, numero: str = "", usuario_id: int | None = None) -> InstanciaWhatsApp:
    with _lock, _session() as s:
        inst = InstanciaWhatsApp(
            nome=nome, numero=numero, usuario_id=usuario_id,
            criado_em=datetime.now().isoformat(timespec="seconds"),
        )
        s.add(inst)
        s.commit()
        return inst


def editar_instancia(instancia_id: int, **campos) -> InstanciaWhatsApp | None:
    with _lock, _session() as s:
        inst = s.get(InstanciaWhatsApp, instancia_id)
        if not inst:
            return None
        for k, v in campos.items():
            if v is not None and hasattr(inst, k):
                setattr(inst, k, v)
        s.add(inst)
        s.commit()
        return inst


# ---------------------------------------------------------------------------
# Vagas (boxes de atendimento)
# ---------------------------------------------------------------------------


def listar_vagas() -> list[Vaga]:
    with _session() as s:
        return list(s.exec(select(Vaga).order_by(Vaga.ordem)).all())


def get_vaga(vaga_id: int) -> Vaga | None:
    with _session() as s:
        return s.get(Vaga, vaga_id)


def criar_vaga(nome: str, descricao: str = "", ordem: int = 0) -> Vaga:
    with _lock, _session() as s:
        v = Vaga(nome=nome, descricao=descricao, ordem=ordem)
        s.add(v)
        s.commit()
        return v


def editar_vaga(vaga_id: int, **campos) -> Vaga | None:
    with _lock, _session() as s:
        v = s.get(Vaga, vaga_id)
        if not v:
            return None
        for k, v2 in campos.items():
            if v2 is not None and hasattr(v, k):
                setattr(v, k, v2)
        s.add(v)
        s.commit()
        return v


def deletar_vaga(vaga_id: int) -> bool:
    with _lock, _session() as s:
        v = s.get(Vaga, vaga_id)
        if not v:
            return False
        s.delete(v)
        s.commit()
    return True


# ---------------------------------------------------------------------------
# Transferencia de atendimento (destinos)
# ---------------------------------------------------------------------------


def listar_destinos_transferencia() -> list[TransferenciaDestino]:
    with _session() as s:
        return list(s.exec(select(TransferenciaDestino).where(TransferenciaDestino.ativo)).all())


def get_destino_transferencia(nome: str) -> TransferenciaDestino | None:
    with _session() as s:
        stmt = select(TransferenciaDestino).where(
            TransferenciaDestino.nome == nome,
            TransferenciaDestino.ativo,
        )
        return s.exec(stmt).first()


def criar_destino_transferencia(nome: str, telefone: str = "", instancia_id: int | None = None, mensagem: str = "") -> TransferenciaDestino:
    with _lock, _session() as s:
        d = TransferenciaDestino(
            nome=nome,
            telefone=telefone,
            instancia_id=instancia_id,
            mensagem=mensagem or f"Voce sera atendido pelo {nome} em breve.",
        )
        s.add(d)
        s.commit()
        return d


def deletar_destino_transferencia(destino_id: int) -> bool:
    with _lock, _session() as s:
        d = s.get(TransferenciaDestino, destino_id)
        if not d:
            return False
        s.delete(d)
        s.commit()
    return True


# ---------------------------------------------------------------------------
# Lembretes (config + busca)
# ---------------------------------------------------------------------------


def get_lembrete_config() -> LembreteConfig:
    with _session() as s:
        c = s.get(LembreteConfig, 1)
        if c is None:
            c = LembreteConfig(id=1)
            s.add(c)
            s.commit()
        return c


def update_lembrete_config(**campos) -> LembreteConfig:
    with _lock, _session() as s:
        c = s.get(LembreteConfig, 1)
        if c is None:
            c = LembreteConfig(id=1)
        for k, v in campos.items():
            if v is not None and hasattr(c, k):
                setattr(c, k, v)
        s.add(c)
        s.commit()
        return c


def agendamentos_precisando_lembrete(agora: str, horas_antes: int, stage: int = 0) -> list[Agendamento]:
    """Agendamentos vigentes que precisam de lembrete no stage especificado.

    stage=0: primeiro aviso (lembretes_enviados == 0)
    stage=1: segundo aviso (lembretes_enviados == 1)

    Uma confirmação antecipada não substitui o lembrete do dia anterior.
    Inclua os já confirmados que ainda não receberam o aviso.

    O lembrete de confirmação é uma regra de calendário: deve ser enviado no
    dia anterior ao atendimento. `horas_antes` permanece na assinatura por
    compatibilidade com chamadas antigas, mas não transforma a regra em uma
    janela móvel (que faria um atendimento de 09/11 ser lembrado em 05/11 se
    a configuração estivesse em 96 horas).
    """
    amanha = (datetime.fromisoformat(agora).date() + timedelta(days=1)).isoformat()
    inicio_amanha = f"{amanha}T00:00"
    inicio_depois_de_amanha = f"{amanha}T23:59:59"
    with _session() as s:
        return list(
            s.exec(
                select(Agendamento)
                .where(
                    Agendamento.status.in_(STATUS_VIGENTES),
                    Agendamento.inicio >= inicio_amanha,
                    Agendamento.inicio <= inicio_depois_de_amanha,
                    Agendamento.lembretes_enviados == stage,
                    Agendamento.lembrete_em_processamento == 0,
                )
            ).all()
        )


def reservar_lembrete(agendamento_id: int, stage: int, agora: str) -> bool:
    """Reserva um lembrete de forma atômica para apenas um worker enviá-lo."""
    limite = (datetime.fromisoformat(agora) - timedelta(minutes=15)).isoformat(timespec="seconds")
    # UPDATE condicional: o lock Python nÃ£o protege processos diferentes.
    # O SQLite garante que somente uma tentativa altere a linha.
    with engine.begin() as conn:
        resultado = conn.exec_driver_sql(
            """
            UPDATE agendamento
               SET lembrete_em_processamento = 1,
                   lembrete_processamento_em = ?
             WHERE id = ?
               AND status IN ('ativo', 'confirmado')
               AND lembretes_enviados = ?
               AND (lembrete_em_processamento = 0 OR lembrete_processamento_em < ?)
            """,
            (agora, agendamento_id, stage, limite),
        )
        return resultado.rowcount == 1


def registrar_lembrete_manual(agendamento_id: int, agora: str) -> bool:
    """Marca a confirmaÃ§Ã£o enviada pelo painel como os dois estÃ¡gios feitos."""
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or a.status != "ativo":
            return False
        a.lembretes_enviados = 2
        a.ultimo_lembrete = agora
        a.aguardando_confirmacao = 1
        a.lembrete_em_processamento = 0
        a.lembrete_processamento_em = ""
        s.add(a)
        s.commit()
        return True


def liberar_lembrete(agendamento_id: int) -> None:
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if a:
            a.lembrete_em_processamento = 0
            a.lembrete_processamento_em = ""
            s.add(a)
            s.commit()


def concluir_lembrete(agendamento_id: int, stage: int, agora: str) -> bool:
    with _lock, _session() as s:
        a = s.get(Agendamento, agendamento_id)
        if not a or not a.lembrete_em_processamento or a.lembretes_enviados != stage:
            return False
        a.lembretes_enviados = stage + 1
        a.ultimo_lembrete = agora
        a.aguardando_confirmacao = 1
        a.lembrete_em_processamento = 0
        a.lembrete_processamento_em = ""
        s.add(a)
        s.commit()
        return True
# ---------------------------------------------------------------------------
# Util
# ---------------------------------------------------------------------------


def como_dict(obj) -> dict:
    return obj.model_dump()


init_db()
