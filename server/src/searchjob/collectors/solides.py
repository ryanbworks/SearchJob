"""Coletor do portal público Sólides Vagas (vagas.solides.com.br).

Usa o mesmo endpoint JSON que o portal consome no navegador (o ``robots.txt`` permite o
acesso), com poucas requisições e intervalo entre páginas. A Sólides é forte em empresas
pequenas e médias do Nordeste.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator, Sequence
from typing import Any

import httpx

from ..models import JobPosting
from ..skills import extract_skills, normalize
from .base import USER_AGENT, clean_text, split_city

log = logging.getLogger(__name__)

API_URL = "https://vagas.solides.com.br/api/vacancies"
JOB_URL = "https://vagas.solides.com.br/vaga/{id}"
PAGE_SIZE = 25  # acima disso a API responde 500

_WORKPLACE = {"presencial": "on-site", "hibrido": "hybrid", "remoto": "remote"}

# A busca da Sólides também procura o termo na descrição, então vêm vagas de outras áreas
# ("Analista Fiscal" que cita "suporte ao time"). Só ficam as vagas com o termo no título
# ou com uma palavra de TI no título.
_IT_TITLE_RE = re.compile(
    r"\b(ti|t\.i\.?|informatica|suporte|help ?desk|service ?desk|infraestrutura|redes?|"
    r"sistemas?|desenvolvedor[a]?|programador[a]?|software|full ?stack|front ?end|"
    r"back ?end|noc|tecnologia)\b"
)


_SERVICE_TITLE_RE = re.compile(
    r"\b(atendente|atendimento|teleatendimento|telemarketing|call ?center|contact ?center|"
    r"central de relacionamento|relacionamento com (o )?cliente|sac|chat|receptivo|"
    r"suporte|customer|cx|experiencia do cliente)\b"
)


def is_relevant(title: str, term: str, title_re: re.Pattern[str] = _IT_TITLE_RE) -> bool:
    norm_title = normalize(title)
    return normalize(term) in norm_title or bool(title_re.search(norm_title))


def _salary_line(salary: dict[str, Any] | None) -> str:
    """Texto de salário para o filtro de faixa salarial, quando a vaga informa."""
    if not salary:
        return ""
    low, high = _money(salary.get("initialRange")), _money(salary.get("finalRange"))
    if low and high:
        return f"Salário: R$ {low} a R$ {high}"
    if low or high:
        return f"Salário: R$ {low or high}"
    return ""


def _money(value: Any) -> str:
    """2374.5 → '2.374,50' (formato brasileiro, que o filtro de salário entende)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    return f"{number:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def parse_job(item: dict[str, Any]) -> JobPosting:
    title = (item.get("title") or "").strip()
    seniority = ", ".join(s.get("name", "") for s in item.get("seniority") or [] if s.get("name"))
    contract = ", ".join(
        c.get("name", "") for c in item.get("recruitmentContractType") or [] if c.get("name")
    )
    extras = [
        f"Nível: {seniority}" if seniority else "",
        f"Contratação: {contract}" if contract else "",
        _salary_line(item.get("salary")),
    ]
    description = "\n".join(
        part for part in [clean_text(item.get("description")), *extras] if part
    )
    city = (item.get("city") or {}).get("name")
    state = (item.get("state") or {}).get("name")
    due = (item.get("date") or {}).get("due")
    return JobPosting(
        source="solides",
        external_id=str(item["id"]),
        title=title,
        url=JOB_URL.format(id=item["id"]),
        company=(item.get("companyName") or "").strip() or None,
        description=description,
        city=city or None,
        state=state or None,
        workplace_type=_WORKPLACE.get(normalize(item.get("jobType") or "")),
        published_at=item.get("createdAt"),
        deadline=due,
        skills=extract_skills(f"{title}\n{description}"),
    )


class SolidesCollector:
    source = "solides"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        max_pages: int = 4,
        delay_seconds: float = 1.0,
        cities: Sequence[str] = (),
    ):
        self.client = client or httpx.Client(
            timeout=30, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
        )
        self.max_pages = max_pages
        self.delay_seconds = delay_seconds
        self.locations: list[str] = []
        for entry in cities:
            city, uf = split_city(entry)
            if not city:
                continue
            if uf:
                self.locations.append(f"{city} - {uf}")
            else:
                log.warning("Sólides: '%s' sem UF (use 'Cidade - UF'); cidade ignorada", entry)

    def _filters(self, remote_only: bool = False) -> list[dict[str, str]]:
        """Só remoto, Brasil todo (sem cidades) ou cada cidade + as vagas remotas."""
        remote = {"jobsType": "remoto"}
        if remote_only:
            return [remote]
        if not self.locations:
            return [{}]
        return [{"locations": loc} for loc in self.locations] + [remote]

    def fetch(self, term: str, *, remote_only: bool = False) -> Iterator[JobPosting]:
        seen: set[str] = set()
        # Termos "só home office" (ex.: call center) não são de TI: valem palavras de atendimento.
        title_re = _SERVICE_TITLE_RE if remote_only else _IT_TITLE_RE
        for index, extra in enumerate(self._filters(remote_only)):
            if index and self.delay_seconds:
                time.sleep(self.delay_seconds)
            for job in self._fetch_pages(term, extra):
                if job.external_id not in seen and is_relevant(job.title, term, title_re):
                    seen.add(job.external_id)
                    yield job

    def _fetch_pages(self, term: str, extra: dict[str, str]) -> Iterator[JobPosting]:
        for page in range(1, self.max_pages + 1):
            if page > 1 and self.delay_seconds:
                time.sleep(self.delay_seconds)
            resp = self.client.get(
                API_URL, params={"page": page, "take": PAGE_SIZE, "title": term, **extra}
            )
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("data") or []
            for item in items:
                try:
                    yield parse_job(item)
                except (KeyError, TypeError, AttributeError) as exc:
                    log.warning("Vaga da Sólides ignorada (formato inesperado): %s", exc)
            if not items or page >= (payload.get("totalPages") or 0):
                break
