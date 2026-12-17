"""F2.6, plano B (17-12): a API lê as cópias mv_*, nunca uma view que alcance o espelho."""

import re
from pathlib import Path

from leitesol_api.infrastructure.fabric import CATALOG_ENTITIES, ENTITY_BY_NAME

SRC = Path(__file__).resolve().parents[1] / "src"

# Única view que a API pode ler: a âncora de e-mail, que lê só a cópia da planilha de RLS.
ALLOWED_VIEWS = {"vw_rls_usuario_equipe"}


def test_analytical_entities_read_the_materialized_copies() -> None:
    views = [entity for entity in CATALOG_ENTITIES if entity.kind == "view"]
    assert views
    assert all(entity.table.startswith("mv_") for entity in views)


def test_public_entity_names_did_not_change() -> None:
    assert ENTITY_BY_NAME["dim_cliente"].table == "mv_dim_cliente"
    assert ENTITY_BY_NAME["fato_faturamento"].table == "mv_fato_faturamento"


def test_api_sql_never_reads_a_view_that_reaches_the_mirror() -> None:
    found = {
        (path.relative_to(SRC).as_posix(), name)
        for path in SRC.rglob("*.py")
        for name in re.findall(r"\[IA_COMERCIAL\]\.\[(vw_\w+)\]", path.read_text(encoding="utf-8"))
        if name not in ALLOWED_VIEWS
    }
    assert not found
