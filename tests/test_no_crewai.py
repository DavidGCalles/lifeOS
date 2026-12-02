"""Guarda anti-CrewAI — v3-FR-04 (#163).

Si crewai reaparece en el código del edge o en sus manifests, este test
falla. El catálogo legacy (agents.yaml con router y tools falsos) ya no
existe en la rama: quedó salvado en main.
"""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _archivos_del_edge():
    paths = list((REPO / "src").rglob("*.py"))
    paths += [
        REPO / "requirements.txt",
        REPO / "requirements-dev.txt",
        REPO / "Dockerfile",
        REPO / "docker-compose.yml",
    ]
    return [(p, p.read_text(encoding="utf-8")) for p in paths if p.exists()]


def test_cero_crewai_en_el_edge():
    for path, text in _archivos_del_edge():
        assert "crewai" not in text.lower(), (
            f"crewai reapareció en {path.relative_to(REPO)}"
        )
