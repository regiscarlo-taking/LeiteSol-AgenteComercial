"""F2.6, plano B (17-12): o agente lê as cópias mv_*, nunca uma view que alcance o espelho.

As vw_* leem o espelho por três partes, e a identidade do agente não tem acesso
ao espelho: uma consulta a elas falha por permissão no ambiente real, enquanto
os testes com fetcher falso continuariam passando. Este teste fecha essa porta.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

# Única view que o agente pode ler: ela lê só a cópia da planilha de RLS no Warehouse.
ALLOWED_VIEWS = {"vw_rls_usuario_equipe"}


def test_agent_sql_never_reads_a_view_that_reaches_the_mirror() -> None:
    found = {
        (path.relative_to(SRC).as_posix(), name)
        for path in SRC.rglob("*.py")
        for name in re.findall(r"\[IA_COMERCIAL\]\.\[(vw_\w+)\]", path.read_text(encoding="utf-8"))
        if name not in ALLOWED_VIEWS
    }
    assert not found
