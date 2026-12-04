"""Modalidades comerciais: serviço rápido não ocupa vaga na agenda."""

import re
import unicodedata


def normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFD", texto.lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9/]+", " ", texto).strip()


# Mesma classificação já documentada no projeto original myAutoAtendMCP.
PADROES = (
    (r"\balinhamento\b", "alinhamento"),
    (r"\bbalanceamento(?: de rodas)?\b", "balanceamento de rodas"),
    (r"\btroca (?:de |do |dos )?oleo(?: e filtros?)?\b", "troca de óleo"),
    (r"\btroca (?:de |do |dos )?filtros?\b", "troca de filtros"),
    (r"\btroca (?:de |das? )?pastilhas?(?: de freio)?\b", "troca de pastilhas de freio"),
)


def identificar(texto: str) -> list[str]:
    assunto = normalizar(texto)
    return [nome for padrao, nome in PADROES if re.search(padrao, assunto)]


def somente_rapidos(texto: str) -> bool:
    assunto = normalizar(texto)
    if not identificar(assunto):
        return False
    for padrao, _ in PADROES:
        assunto = re.sub(padrao, " ", assunto)
    if re.search(r"\be\s+(?!(?:qual|quanto|o|voces|posso|hoje)\b)\w+", assunto):
        return False
    # Sintomas/diagnóstico e pedidos mistos continuam no agente normal.
    return not re.search(
        r"\b(?:pneus?|borracharia|estepe|motor|cambio|embreagem|cabecote|"
        r"correia|corrente|suspensao|amortecedores?|freios?|revisao|diagnostico|"
        r"barulhos?|ruidos?|falhas?|luz|luzes|vazando|vazamento|radiador|"
        r"arrefecimento|injecao|ar condicionado|cancelar|reagendar|status|"
        r"andamento|como|porque|demora|duracao|troca|conserto|bateria|"
        r"trouxe|comprei|fornecid[oa]|nao quero|nao preciso)\b", assunto,
    )
