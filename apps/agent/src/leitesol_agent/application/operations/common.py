"""Peças comuns às operações: universo, filtros, produto, calendário e métricas.

Toda operação de faturamento parte do mesmo universo - fato + produto +
cliente, só Produto Acabado (RT13), sem cadastro de exterior (RT14) e dentro
da carteira do usuário (RT34) - e aceita os mesmos filtros opcionais. Manter
isso num lugar só garante que duas operações nunca respondam sobre universos
diferentes para a mesma pergunta.

A venda é atribuída ao vendedor ATUAL do cliente (vw_dim_cliente.RCAAtual =
BISA1.A1_VEND), como faz o Power BI na coluna "vend atual" - nunca ao vendedor
que faturou (f.VendedorId). Vale para o recorte de alçada, para o filtro de
vendedor e para todo agrupamento por vendedor (AIC-290, 07-10).
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from leitesol_agent.application.operations.base import SqlFetcher, normalize_term
from leitesol_agent.application.where_filters import compile_where_filters
from leitesol_agent.domain.models import Scope

# Piso da base histórica da vw_fato_faturamento (Data >= 2025-01-01), e não um
# ano fixo: nenhuma consulta filtra por ele. Serve só para avisar (BASE2025)
# quando a janela pedida começa antes de haver dado.
HISTORY_START = date(2025, 1, 1)

FAT_RS = "f.Vendas_R - f.Dev_R"
FAT_KG = "f.Vendas_Kg + f.Bonif_Kg - f.Dev_Kg"

# As operações leem as cópias mv_* das views, com as mesmas colunas. As vw_*
# leem o espelho por três partes, e a identidade do agente não tem acesso ao
# espelho (F2.6, plano B, 17-12). As cópias são recarregadas pela procedure
# IA_COMERCIAL.prc_recarregar_mv.
UNIVERSE_FROM = """
    FROM [IA_COMERCIAL].[mv_fato_faturamento] f
    JOIN [IA_COMERCIAL].[mv_dim_produto] p ON p.ProdutoId = f.ProdutoId
    JOIN [IA_COMERCIAL].[mv_dim_cliente] c ON c.ClienteId = f.ClienteId
    LEFT JOIN [IA_COMERCIAL].[mv_dim_representante] r ON r.RepresentanteId = c.RCAAtual
"""

METRICS = {
    "fat_rs": ("FAT R$", "R$"),
    "fat_kg": ("FAT KG", "KG"),
    "fat_tons": ("FAT TONS", "t"),
}

LAST_CLOSED_SQL = """
    SELECT MAX(CASE WHEN MesFechado = 1 THEN Data END) AS UltimaFechada
    FROM [IA_COMERCIAL].[mv_dim_calendario]
"""

OPEN_MONTHS_SQL = """
    SELECT MAX(CASE WHEN MesFechado = 0 THEN 1 ELSE 0 END) AS TemParcial
    FROM [IA_COMERCIAL].[mv_dim_calendario]
    WHERE Data >= ? AND Data < ?
"""

PRODUCT_TERMS_SQL = """
    SELECT DISTINCT TermoNormalizado
    FROM [IA_COMERCIAL].[mv_produto_termo]
"""

# Sinônimos de produto (RT35): só as linhas do glossário que apontam para o
# produto. LEFT em vez de LIKE porque '[' é curinga no LIKE do T-SQL.
PRODUCT_SYNONYMS_SQL = """
    SELECT termo, sinonimos
    FROM [IA_COMERCIAL].[AGT_GLOSSARIO]
    WHERE LEFT(objeto_alvo, 12) = 'Dim Produto['
       OR objeto_alvo = 'IA_COMERCIAL.vw_produto_termo'
"""

PRODUCT_TREE_SQL = """
    SELECT TOP 1 1 AS Existe
    FROM [IA_COMERCIAL].[mv_dim_produto]
    WHERE UPPER(Familia) = ? OR UPPER(Grupamento) = ? OR UPPER(Subtotal) = ?
"""

STOPWORDS = frozenset({"DE", "DO", "DA", "DOS", "DAS", "EM", "E", "O", "A"})


@dataclass(slots=True)
class Where:
    """Cláusulas AND e seus parâmetros, na ordem em que aparecem no SQL."""

    clauses: list[str] = field(default_factory=list)
    params: list[Any] = field(default_factory=list)

    def add(self, clause: str, *params: Any) -> None:
        self.clauses.append(clause)
        self.params.extend(params)

    @property
    def sql(self) -> str:
        return "".join(f"  AND {clause}\n" for clause in self.clauses)


def round_money(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def round_kg(value: float) -> int:
    # RT16: KG sem casas decimais, 0,5 sobe - para bater com o painel.
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def metric_value(name: str, fat_rs: float, fat_kg: float) -> float | int:
    if name == "fat_rs":
        return round_money(fat_rs)
    if name == "fat_kg":
        return round_kg(fat_kg)
    return round(fat_kg / 1000, 3)


def month_label(value: date) -> str:
    return value.strftime("%Y-%m")


# O cadastro grava os códigos com zeros à esquerda: cliente 017351, loja 01
# (ClienteId 01735101) e grupo de venda 000534. Quem pergunta digita "17351" ou
# "534"; sem recompor os zeros, o filtro não acha nada e a resposta vem vazia.
CLIENT_CODE_WIDTH = 6
CLIENT_ID_WIDTH = 8
GROUP_CODE_WIDTH = 6


def padded(value: str, width: int) -> list[str]:
    """O valor como veio e, se for número mais curto, com os zeros recompostos."""
    if value.isdigit() and len(value) < width:
        return [value, value.zfill(width)]
    return [value]


def client_id_candidates(value: str) -> list[str]:
    """Cliente + loja tem 8 posições; com 7, faltou o zero da frente."""
    if len(value) == CLIENT_ID_WIDTH - 1:
        return padded(value, CLIENT_ID_WIDTH)
    return [value]


def _in(column: str, values: list[str]) -> str:
    return f"{column} IN ({', '.join('?' for _ in values)})"


# Nome de cliente/rede já resolvido para a rede (application/client_names.py):
# filtra SÓ pela rede, sem cair no código de cliente de mesmo número.
REDE_PREFIX = "rede:"


def client_filter(text: str) -> tuple[str, list[Any]]:
    if text.startswith(REDE_PREFIX):
        return "c.Rede = ?", [text[len(REDE_PREFIX):]]
    digits = "".join(char for char in text if char.isdigit())
    cnpj = "REPLACE(REPLACE(REPLACE(c.CNPJ, '.', ''), '/', ''), '-', '')"
    if len(digits) == 14:
        return f"{cnpj} = ?", [digits]
    value = text.strip()
    if len(digits) == 8 and value == digits:
        # Oito dígitos é raiz de CNPJ OU código de cliente + loja (01735101).
        return "(c.CNPJRaiz = ? OR c.ClienteId = ?)", [digits, digits]
    client_ids = client_id_candidates(value)
    client_codes = padded(value, CLIENT_CODE_WIDTH)
    groups = padded(value, GROUP_CODE_WIDTH)
    clause = (
        f"({_in('c.ClienteId', client_ids)} OR {_in('c.ClienteCodigo', client_codes)} "
        f"OR {_in('c.Rede', groups)} OR UPPER(c.GrupoVendaDescricao) = ?)"
    )
    return clause, [*client_ids, *client_codes, *groups, normalize_term(value)]


def group_filter(text: str) -> tuple[str, list[Any]]:
    value = text.strip()
    groups = padded(value, GROUP_CODE_WIDTH)
    return (
        f"({_in('c.Rede', groups)} OR {_in('c.GrupoVendaCodigo', groups)})",
        [*groups, *groups],
    )


def product_filter(fetcher: SqlFetcher, text: str) -> tuple[str, list[Any]] | None:
    """Filtro de produto por lista fechada (RT35). None = termo fora da lista."""
    node = normalize_term(text)
    if fetcher.fetch(PRODUCT_TREE_SQL, (node, node, node)):
        return "(UPPER(p.Familia) = ? OR UPPER(p.Grupamento) = ? OR UPPER(p.Subtotal) = ?)", [
            node,
            node,
            node,
        ]

    known = {row["TermoNormalizado"] for row in fetcher.fetch(PRODUCT_TERMS_SQL)}
    phrases = {term: term for term in known}
    terms = match_phrases(node, phrases)
    if terms is None:
        # Palavra fora da lista: tenta o sinônimo do glossário (bolsa -> granel).
        phrases.update(product_synonyms(fetcher, known))
        terms = match_phrases(node, phrases)
    if not terms:
        return None
    placeholders = ", ".join("?" for _ in terms)
    return (
        "p.ProdutoId IN (SELECT t.ProdutoId FROM [IA_COMERCIAL].[mv_produto_termo] t "
        f"WHERE t.TermoNormalizado IN ({placeholders}) "
        "GROUP BY t.ProdutoId HAVING COUNT(DISTINCT t.TermoNormalizado) = ?)",
        [*terms, len(terms)],
    )


def product_synonyms(fetcher: SqlFetcher, known: set[str]) -> dict[str, str]:
    """Sinônimo -> termo da lista, a partir do AGT_GLOSSARIO.

    Só valem as linhas cujo termo principal existe na vw_produto_termo (granel,
    almofada, pack...). Um sinônimo que já é termo da lista guarda o próprio
    sentido, e um sinônimo que leva a dois termos diferentes fica de fora - o
    agente pergunta em vez de escolher.
    """
    targets: dict[str, set[str]] = {}
    for row in fetcher.fetch(PRODUCT_SYNONYMS_SQL):
        canonical = normalize_term(row["termo"] or "")
        if canonical not in known:
            continue
        for synonym in (row["sinonimos"] or "").split(";"):
            phrase = normalize_term(synonym)
            if phrase and phrase not in known:
                targets.setdefault(phrase, set()).add(canonical)
    return {phrase: next(iter(found)) for phrase, found in targets.items() if len(found) == 1}


def match_phrases(node: str, phrases: dict[str, str]) -> list[str] | None:
    """Cobre o texto com frases conhecidas, da mais longa para a mais curta.

    Devolve os termos da lista (sem repetição) ou None se sobrar palavra que
    não é frase conhecida nem palavra de ligação.
    """
    words = node.split()
    longest = max((len(phrase.split()) for phrase in phrases), default=0)
    found: list[str] = []
    start = 0
    while start < len(words):
        for size in range(min(longest, len(words) - start), 0, -1):
            term = phrases.get(" ".join(words[start : start + size]))
            if term:
                if term not in found:
                    found.append(term)
                start += size
                break
        else:
            if words[start] not in STOPWORDS:
                return None
            start += 1
    return sorted(found)


def product_question(text: str) -> str:
    return (
        f'Não reconheci "{text}" como produto, família ou termo de produto cadastrado. '
        "Pode indicar o produto de outra forma?"
    )


def universe_where(
    values: dict[str, Any],
    scope: Scope,
    product: tuple[str, list[Any]] | None = None,
) -> Where:
    """Universo comum + filtros opcionais presentes em `values`."""
    where = Where()
    where.add("p.FlagProdutoAcabado = 1")
    where.add("c.FlagExterior = 0")
    if not scope.sees_everything:
        sellers = sorted(scope.sellers)
        where.add(f"c.RCAAtual IN ({', '.join('?' for _ in sellers)})", *sellers)

    if values.get("uf"):
        where.add("c.UF = ?", values["uf"].strip().upper())
    if values.get("municipio"):
        where.add("UPPER(c.Municipio) = ?", normalize_term(values["municipio"]))
    if values.get("segmento"):
        where.add(
            "(c.SegmentoCodigo = ? OR UPPER(c.SegmentoDescricao) = ?)",
            values["segmento"].strip(),
            normalize_term(values["segmento"]),
        )
    if values.get("vendedor_rca"):
        where.add(
            "(c.RCAAtual = ? OR UPPER(r.Representante) = ?)",
            values["vendedor_rca"].strip(),
            normalize_term(values["vendedor_rca"]),
        )
    if values.get("cliente_rede"):
        clause, params = client_filter(values["cliente_rede"])
        where.add(clause, *params)
    if values.get("cliente_loja", "").startswith(REDE_PREFIX):
        clause, params = client_filter(values["cliente_loja"])
        where.add(clause, *params)
    elif values.get("cliente_loja"):
        value = values["cliente_loja"].strip()
        client_ids = client_id_candidates(value)
        client_codes = padded(value, CLIENT_CODE_WIDTH)
        where.add(
            f"({_in('c.ClienteId', client_ids)} OR {_in('c.ClienteCodigo', client_codes)})",
            *client_ids,
            *client_codes,
        )
    if values.get("rede_id"):
        clause, params = group_filter(values["rede_id"])
        where.add(clause, *params)
    if product:
        where.add(product[0], *product[1])
    filter_clauses, filter_params = compile_where_filters(values.get("where", []))
    for clause, param in zip(
        filter_clauses, _group_filter_params(filter_clauses, filter_params), strict=True
    ):
        where.add(clause, *param)
    return where


def _group_filter_params(clauses: list[str], params: list[Any]) -> list[tuple[Any, ...]]:
    """Recupera a quantidade de valores parametrizados de cada predicado compilado."""
    grouped: list[tuple[Any, ...]] = []
    offset = 0
    for clause in clauses:
        count = clause.count("?")
        grouped.append(tuple(params[offset : offset + count]))
        offset += count
    if offset != len(params):
        raise ValueError("WHERE filter parameters do not match their clauses.")
    return grouped


def as_date(value: Any) -> date:
    """Data vinda do driver (date, datetime ou texto ISO, conforme o caminho)."""
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return value if type(value) is date else value.date()


def last_closed_month(fetcher: SqlFetcher) -> date | None:
    rows = fetcher.fetch(LAST_CLOSED_SQL)
    value = rows[0]["UltimaFechada"] if rows else None
    return as_date(value) if value is not None else None


def has_open_month(fetcher: SqlFetcher, start: date, end_exclusive: date) -> bool:
    rows = fetcher.fetch(OPEN_MONTHS_SQL, (start, end_exclusive))
    return bool(rows and rows[0]["TemParcial"])
