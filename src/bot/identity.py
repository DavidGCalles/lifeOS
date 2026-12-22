"""Registro de identidad del edge — v3-FR-11a (#187).

El edge es el único que sabe QUÉ telegram_id hay detrás de cada mensaje:
el substrato jamás recibe identidad por el payload (extra=forbid, patrón
ADR-012 D6 — el cableado del dispatch con entity+actor es el 11b, #188).
Este módulo es el registro local de ese mapeo telegram_id→entity_id y del
flujo de alta runtime: desconocido → PENDING → autorización ADMIN vía
coreai_register_entity (ADR-012-A de coreAI, ya en main), que devuelve la
entity_id de la entidad nacida con origin='runtime'.

Gobernanza en dos capas, sin solaparse:

- La del substrato (D8/D9 del addendum): quién puede registrar lo manda
  el flag can_register del YAML del despliegue — el edge no puede
  otorgarlo ni sortearlo. El despachante de la tool es SIEMPRE el slug
  del ADMIN que autoriza.
- La del edge (esta): qué telegram_id manda sobre qué entidad. Los
  estados locales son PENDING (alta pedida, aún sin entidad) y ADMIN
  (autorizado, con entity_id resuelta, puede autorizar a su vez). Sin
  autorización no hay mapeo utilizable: resolve() solo devuelve entidades
  de los ADMIN.

Colisión de slug LOCAL = fallo determinista con catálogo inline (estilo
ADR-006), igual que la del substrato: dos altas reclamando el mismo slug
no se resuelven solas, las decide un ADMIN con el catálogo delante. La
colisión del SUBSTRATO llega como SubstrateError con su propio veneno y
se propaga tal cual (el registro local NO cambia de estado: la alta no
ocurrió).

La persistencia es un JSON plano opcional (default: solo memoria): es un
registro de gobernanza de borde, no memoria de substrato (DoD del #169:
el edge NO persiste memoria propia; esto no es memoria, es identidad).
"""
import json
import logging
import re
from dataclasses import dataclass

from .mcp import SubstrateError

log = logging.getLogger("edge-bot.identity")

# charset del contrato del substrato (RegisterEntityRequest: [a-z0-9_-],
# máx 64) — la validación local rebate ANTES de abrir el canal MCP
SLUG_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")

STATUS_PENDING = "PENDING"
STATUS_ADMIN = "ADMIN"


class IdentityError(RuntimeError):
    """Fallo determinista del registro local (validación de forma,
    colisión de slug, autorización sin privilegio o objetivo sin alta).
    El cableado del 11b (#188) lo traduce en un aviso al usuario: nunca
    es una excepción que tumbe el loop (lección del 02a)."""


@dataclass(frozen=True)
class IdentityRecord:
    """Fila del registro local. entity_id solo existe para los ADMIN
    (la entidad nace en el substrato con la autorización, no antes)."""

    telegram_id: int
    status: str
    slug: str
    label: str | None = None
    entity_id: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.status == STATUS_ADMIN


def _catalog(records: list[IdentityRecord]) -> str:
    """Catálogo inline de slugs reclamados (estilo ADR-006): la colisión
    se decide con la lista delante, no a ciegas."""
    slugs = sorted({r.slug for r in records if r.slug})
    return ", ".join(slugs) or "ninguno"


class IdentityRegistry:
    """Registro local telegram_id→entity_id + alta runtime PENDING→ADMIN.

    El cliente MCP va inyectado (testable: mock en tests, CoreMCPClient
    en producción); no sabe nada de Telegram ni del LLM. No abre canal
    MCP salvo en authorize(): alta, consulta y baja son puramente
    locales, y authorize() construye el payload clave a clave
    (RegisterEntityRequest es extra=forbid) — jamás reenvía un dict
    crudo."""

    def __init__(self, client=None, path: str | None = None):
        self._client = client
        self._path = path
        self._records: dict[int, dict] = {}
        self._load()

    # --- persistencia (JSON plano opcional) -------------------------

    def _load(self) -> None:
        if not self._path:
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                raw = json.load(f)
            self._records = {
                int(tid): rec for tid, rec in (raw or {}).items()
            }
        except FileNotFoundError:
            return  # primer arranque: registro vacío, no es error
        except (ValueError, TypeError, OSError) as e:
            # fichero corrupto: arranque con registro vacío y aviso
            # ruidoso — la identidad es gobernanza, un JSON corrupto
            # silencioso sería peor que perder altas re-hacibles
            log.error(
                "registro de identidad %s ilegible (%s: %s); arranque "
                "con registro vacío", self._path, type(e).__name__, e,
            )
            self._records = {}

    def _save(self) -> None:
        if not self._path:
            return
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump(self._records, f, ensure_ascii=False, indent=2)

    # --- consultas ---------------------------------------------------

    def resolve(self, telegram_id: int) -> IdentityRecord | None:
        """Mapeo telegram_id→entidad. Solo los ADMIN tienen entidad
        resuelta: un PENDING devuelve su registro (con entity_id=None),
        un desconocido devuelve None — el cableaje del 11b deriva a alta
        con ese None."""
        rec = self._records.get(int(telegram_id))
        return IdentityRecord(telegram_id=int(telegram_id), **rec) if rec else None

    def is_admin(self, telegram_id: int) -> bool:
        rec = self.resolve(telegram_id)
        return bool(rec and rec.is_admin)

    def pending(self) -> list[IdentityRecord]:
        """Altas pedidas y aún sin autorizar (para el ADMIN que consulta)."""
        return sorted(
            (self._as_record(tid, rec) for tid, rec in self._records.items()
             if rec["status"] == STATUS_PENDING),
            key=lambda r: r.telegram_id,
        )

    def _as_record(self, tid: int, rec: dict) -> IdentityRecord:
        return IdentityRecord(
            telegram_id=tid, status=rec["status"], slug=rec["slug"],
            label=rec.get("label"), entity_id=rec.get("entity_id"),
        )

    def _all_records(self) -> list[IdentityRecord]:
        return [self._as_record(tid, rec)
                for tid, rec in self._records.items()]

    # --- alta (local, sin canal) --------------------------------------

    def enroll(self, telegram_id: int, slug: str,
               label: str | None = None) -> IdentityRecord:
        """Un telegram_id desconocido pide el alta: queda PENDING con el
        slug reclamado (idempotente: misma petición = mismo registro).
        Nada viaja al substrato aquí — la entidad solo nace cuando un
        ADMIN autoriza (authorize)."""
        try:
            telegram_id = int(telegram_id)
        except (ValueError, TypeError) as e:
            raise IdentityError(
                f"telegram_id inválido ({type(e).__name__}: {e}): la alta "
                "NO se registró."
            ) from e
        slug = (slug or "").strip()
        if not SLUG_PATTERN.fullmatch(slug):
            raise IdentityError(
                f"El slug {slug!r} no pasa el contrato del substrato "
                "(charset [a-z0-9_-], máx 64): la alta NO se registró. "
                "Elige otro slug."
            )
        existing = self._records.get(telegram_id)
        if existing:
            if existing["slug"] == slug and existing["status"] == STATUS_PENDING:
                # idempotente: re-pedir la MISMA alta no duplica ni falla
                return self._as_record(telegram_id, existing)
            raise IdentityError(
                f"El telegram_id {telegram_id} ya tiene una alta en curso "
                f"(slug {existing['slug']!r}, estado {existing['status']}): "
                "una identidad no acumula altas. Cancela la alta con baja "
                "y vuelve a pedirla si quieres cambiar el slug."
            )
        for other in self._all_records():
            if other.slug == slug:
                raise IdentityError(
                    f"El slug {slug!r} ya está reclamado en este registro "
                    f"({other.status}). La alta NO se registró: fallo "
                    "determinista — reintentar no sirve, elige otro slug. "
                    f"Slugs reclamados: {_catalog(self._all_records())}."
                )
        rec = {"status": STATUS_PENDING, "slug": slug, "label": label,
               "entity_id": None}
        self._records[telegram_id] = rec
        self._save()
        log.info("alta PENDING: telegram_id=%s slug=%r", telegram_id, slug)
        return self._as_record(telegram_id, rec)

    # --- autorización (la única apertura del canal) -------------------

    async def authorize(self, admin_telegram_id: int, telegram_id: int,
                        task: str = "-") -> IdentityRecord:
        """ADMIN autoriza una alta PENDING: nace la entidad en el
        substrato (origin=runtime, ADR-012-A) y el registro local pasa a
        ADMIN con su entity_id. El despachante de la tool es el slug del
        ADMIN (el privilegio real can_register vive en el YAML del
        despliegue — si no lo porta, el substrato rebota con su veneno).

        Raises:
            IdentityError: cableje local roto (sin privilegio de ADMIN,
                objetivo sin alta) — determinista, no se reintenta.
            SubstrateError: el substrato rechazó (colisión D9, sin flag
                D8, transporte): se propaga con su catálogo tal cual; el
                registro local NO cambia de estado.
        """
        admin = self.resolve(admin_telegram_id)
        if not admin or not admin.is_admin:
            raise IdentityError(
                f"La autorización la ejerce solo un ADMIN del registro "
                "local: telegram_id "
                f"{admin_telegram_id} no lo es. La alta NO se autorizó."
            )
        target = self.resolve(telegram_id)
        if not target or target.status != STATUS_PENDING:
            estado = target.status if target else "sin alta"
            raise IdentityError(
                f"Solo se autoriza una alta PENDING: telegram_id "
                f"{telegram_id} está {estado}. La autorización NO se hizo."
            )
        # payload clave a clave (RegisterEntityRequest es extra=forbid):
        # identidad del despachante por argumento de tool, nunca por
        # payload (misma familia de decisión que el #113 del substrato)
        payload = {"entity": admin.slug, "slug": target.slug}
        if target.label:
            payload["label"] = target.label
        raw = await self._client.call("coreai_register_entity", payload, task)
        try:
            data = json.loads(raw)
            entity_id = data["entity_id"]
            slug_back = data["slug"]
            origin = data["origin"]
        except (ValueError, KeyError, TypeError) as e:
            raise SubstrateError(
                f"core-mcp coreai_register_entity task={task}: respuesta "
                f"con forma inesperada (esperaba entity_id, slug y origin): "
                f"{type(e).__name__}: {e} — raw: {raw[:200]}"
            ) from e
        if origin != "runtime":
            # la entidad nacida de una alta runtime SIEMPRE lleva
            # origin='runtime' (D7): otra cosa es una respuesta ajena
            raise SubstrateError(
                f"core-mcp coreai_register_entity task={task}: origin "
                f"{origin!r} inesperado (esperaba 'runtime')"
            )
        if slug_back != target.slug:
            raise SubstrateError(
                f"core-mcp coreai_register_entity task={task}: slug de "
                f"vuelta {slug_back!r} distinto del pedido "
                f"{target.slug!r}"
            )
        rec = self._records[telegram_id]
        rec["status"] = STATUS_ADMIN
        rec["entity_id"] = str(entity_id)
        self._save()
        log.info(
            "task=%s alta ADMIN: telegram_id=%s slug=%r entity_id=%s "
            "(autorizada por %r)", task, telegram_id, target.slug,
            entity_id, admin.slug,
        )
        return self._as_record(telegram_id, rec)

    # --- baja (local, sin canal) ---------------------------------------

    def remove(self, telegram_id: int) -> bool:
        """Baja del registro local: el mapeo desaparece (idempotente).
        NO toca el substrato: la entidad runtime creada es gobernanza del
        despliegue, su ciclo de vida en la tabla no es negocio del edge
        (si el YAML la reclama, ensure_entities aplica la precedencia D5).
        """
        existed = self._records.pop(int(telegram_id), None) is not None
        if existed:
            self._save()
            log.info("baja de identidad: telegram_id=%s", telegram_id)
        return existed

    def bootstrap_admin(self, telegram_id: int, slug: str) -> IdentityRecord:
        """Raíz de confianza local del primer ADMIN (equivalente al YAML del
        substrato): el primer ADMIN NO puede nacer de una alta runtime.
        Idempotente y sin sobrescribir: si el telegram_id ya tiene registro,
        se devuelve tal cual; si el slug lo reclama otro telegram_id,
        IdentityError determinista. El entity_id de este ADMIN no nace aquí:
        se resuelve en el 11b (#188) o vía el YAML del despliegue."""
        telegram_id = int(telegram_id)
        if not SLUG_PATTERN.fullmatch(slug or ""):
            raise IdentityError(
                f"El slug {slug!r} no pasa el contrato del substrato "
                "([a-z0-9_-], máx 64): bootstrap cancelado."
            )
        existing = self._records.get(telegram_id)
        if existing:
            return self._as_record(telegram_id, existing)
        for other in self._all_records():
            if other.slug == slug:
                raise IdentityError(
                    f"El slug {slug!r} ya está reclamado por otro "
                    "telegram_id: bootstrap cancelado. Slugs reclamados: "
                    f"{_catalog(self._all_records())}."
                )
        rec = {"status": STATUS_ADMIN, "slug": slug, "label": None,
               "entity_id": None}
        self._records[telegram_id] = rec
        self._save()
        log.info("bootstrap ADMIN: telegram_id=%s slug=%r", telegram_id, slug)
        return self._as_record(telegram_id, rec)
