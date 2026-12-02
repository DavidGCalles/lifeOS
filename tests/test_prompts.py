"""Tests del prompt nativo de Jane — v3-FR-04 (#163)."""
from src.bot.prompts import JANE_SYSTEM_V3, PERSONA_NAME, PERSONA_ROLE, system_prompt

# catálogo de tools del yaml legacy: NUNCA debe volver al prompt
CATALOGO_LEGACY = [
    "memory_core",
    "calendar_core",
    "drive_core",
    "attendee_search",
    "user_governance",
]


def test_persona_por_defecto_es_jane():
    assert PERSONA_NAME == "jane"
    assert "Jane" in PERSONA_ROLE


def test_handoff_vive_en_el_prompt():
    # criterios del router legacy absorbidos en el prompt de Jane
    assert "KITCHEN" in JANE_SYSTEM_V3
    lower = JANE_SYSTEM_V3.lower()
    for palabra in ["nevera", "ticket", "recetas", "nutrición"]:
        assert palabra in lower


def test_sin_catalogo_legacy():
    for tool in CATALOGO_LEGACY:
        assert tool not in JANE_SYSTEM_V3


def test_sin_jerga_crewai_ni_router_legacy():
    lower = JANE_SYSTEM_V3.lower()
    assert "crewai" not in lower
    assert "dispatcher" not in lower


def test_superficie_tools_real():
    assert "memory_save" in JANE_SYSTEM_V3
    assert "memory_recall" in JANE_SYSTEM_V3


def test_current_user_resuelto():
    prompt = system_prompt("David")
    assert "{current_user}" not in prompt
    assert "David" in prompt
