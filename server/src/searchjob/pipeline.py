"""Ciclo principal: coletar → filtrar → salvar → analisar com IA."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import httpx

from .analyzer import analyze_pending
from .collectors import Collector, GupyCollector, SolidesCollector
from .collectors.base import split_city
from .config import Settings
from .db import Database
from .filters import enrich, exclusion_reason
from .llm import LLMClient
from .models import JobPosting
from .skills import normalize

log = logging.getLogger(__name__)


def build_collectors(settings: Settings) -> list[Collector]:
    return [
        GupyCollector(
            max_pages=settings.max_pages_per_term,
            delay_seconds=settings.request_delay_seconds,
            cities=settings.preferred_cities,
        ),
        SolidesCollector(
            max_pages=settings.max_pages_per_term,
            delay_seconds=settings.request_delay_seconds,
            cities=settings.preferred_cities,
        ),
    ]


def build_llm(settings: Settings) -> LLMClient:
    return LLMClient(
        settings.llm_base_url,
        settings.llm_model,
        api_key=settings.llm_api_key,
        timeout=settings.llm_timeout_seconds,
    )


def passes_location(
    job: JobPosting, preferred_states: Sequence[str], preferred_cities: Sequence[str] = ()
) -> bool:
    """Vaga remota ou sem localização informada sempre passa.

    Com cidades definidas, a vaga presencial/híbrida precisa ser numa delas; senão vale o
    filtro por estado (vazio = Brasil todo).
    """
    if job.is_remote or (not job.city and not job.state):
        return True
    if preferred_cities:
        wanted_cities = {normalize(split_city(c)[0]) for c in preferred_cities}
        return bool(job.city) and normalize(job.city) in wanted_cities
    if not preferred_states or not job.state:
        return True
    wanted = {normalize(s) for s in preferred_states}
    return normalize(job.state) in wanted


def new_stats() -> dict[str, Any]:
    return {"found": 0, "new": 0, "filtered": 0, "excluded": 0, "excluded_reasons": {},
            "errors": []}


def store_job(
    db: Database,
    settings: Settings,
    job: JobPosting,
    stats: dict[str, Any],
    *,
    remote_only: bool = False,
) -> None:
    """Aplica localização, exclusões e enriquecimento e salva. Usado por todas as fontes.

    ``remote_only``: a vaga veio de um termo "só home office" e precisa ser remota.
    """
    stats["found"] += 1
    if remote_only and not job.is_remote:
        stats["filtered"] += 1
        return
    if not passes_location(job, settings.preferred_states, settings.preferred_cities):
        stats["filtered"] += 1
        return
    reason = exclusion_reason(job, settings.exclude_title_terms, settings.blocked_terms)
    if reason:
        stats["excluded"] += 1
        reasons = stats["excluded_reasons"]
        reasons[reason] = reasons.get(reason, 0) + 1
        return
    enrich(job, settings.max_experience_years)
    if db.upsert_job(job):
        stats["new"] += 1


def collect(
    db: Database,
    settings: Settings,
    collectors: Sequence[Collector] | None = None,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    collectors = collectors if collectors is not None else build_collectors(settings)
    stats = stats if stats is not None else new_stats()
    terms = [(t, False) for t in settings.search_terms]
    terms += [(t, True) for t in settings.remote_only_terms]
    for collector in collectors:
        for term, remote_only in terms:
            try:
                for job in collector.fetch(term, remote_only=remote_only):
                    store_job(db, settings, job, stats, remote_only=remote_only)
            except httpx.HTTPError as exc:
                msg = f"{collector.source} / '{term}': {exc}"
                log.warning("Falha na coleta: %s", msg)
                stats["errors"].append(msg)
    log.info("Coleta concluída: %s", stats)
    return stats


def run_cycle(db: Database, settings: Settings, llm: LLMClient) -> dict[str, Any]:
    stats = collect(db, settings)
    if settings.imap_enabled:
        from .collectors.email_alerts import process_mailbox

        stats["email"] = process_mailbox(db, settings, stats)
    stats["analyzed"] = analyze_pending(
        db, llm, settings.load_profile(), limit=settings.analyze_batch_size
    )
    db.save_run(stats)
    return stats
