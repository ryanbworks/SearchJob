from __future__ import annotations

import httpx

from searchjob.collectors.base import split_city
from searchjob.collectors.solides import SolidesCollector, is_relevant, parse_job

SAMPLE = {
    "id": 959818,
    "title": "Analista de Suporte Técnico Júnior ",
    "description": "<ul><li><p>Atendimento a usuários e <b>Windows</b></p></li></ul>",
    "companyName": "Empresa Exemplo",
    "state": {"id": 13, "name": "Pernambuco", "code": "PE"},
    "city": {"id": 1597, "name": "Recife", "stateId": 13},
    "jobType": "hibrido",
    "createdAt": "2026-11-30",
    "date": {"due": "2027-01-31", "show": False},
    "seniority": [{"id": 4, "name": "Júnior"}],
    "recruitmentContractType": [{"id": 10, "name": "CLT"}],
    "salary": {"type": "range", "initialRange": 2000, "finalRange": 2500.5},
}


def test_split_city():
    assert split_city("Recife - PE") == ("Recife", "PE")
    assert split_city("Abreu e Lima - pe") == ("Abreu e Lima", "PE")
    assert split_city("Recife") == ("Recife", None)
    assert split_city("Embu-Guaçu") == ("Embu-Guaçu", None)


def test_parse_job_maps_fields():
    job = parse_job(SAMPLE)
    assert job.source == "solides"
    assert job.external_id == "959818"
    assert job.url == "https://vagas.solides.com.br/vaga/959818"
    assert job.title == "Analista de Suporte Técnico Júnior"
    assert (job.city, job.state, job.workplace_type) == ("Recife", "Pernambuco", "hybrid")
    assert job.deadline == "2027-01-31"
    assert "<b>" not in job.description
    assert "Nível: Júnior" in job.description
    assert "Salário: R$ 2.000,00 a R$ 2.500,50" in job.description
    assert "Windows" in job.skills


def test_parse_job_tolerates_missing_fields():
    job = parse_job({"id": 1, "title": "Help Desk", "jobType": "remoto"})
    assert job.workplace_type == "remote"
    assert job.city is None and job.company is None


def test_is_relevant():
    assert is_relevant("Analista de Suporte Técnico", "suporte tecnico")
    assert is_relevant("Técnico de TI", "help desk")
    assert is_relevant("Desenvolvedor Full Stack Jr", "programador")
    assert not is_relevant("Analista Fiscal", "suporte tecnico")
    assert not is_relevant("Técnico de Enfermagem", "suporte tecnico")


def test_fetch_queries_each_city_plus_remote_filters_and_dedupes():
    calls: list[dict] = []
    pages = {
        "Recife - PE": [dict(SAMPLE, id=1), dict(SAMPLE, id=2, title="Analista Fiscal")],
        "Paulista - PE": [],
        None: [dict(SAMPLE, id=1), dict(SAMPLE, id=3, jobType="remoto")],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append(params)
        items = pages[params.get("locations")]
        return httpx.Response(200, json={"data": items, "totalPages": 1, "count": len(items)})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    collector = SolidesCollector(
        client, delay_seconds=0, cities=["Recife - PE", "Paulista - PE", "Olinda"]
    )
    jobs = list(collector.fetch("suporte"))

    # Olinda sem UF é ignorada; no fim vem a busca de vagas remotas.
    assert [c.get("locations") for c in calls] == ["Recife - PE", "Paulista - PE", None]
    assert calls[-1]["jobsType"] == "remoto"
    assert all(c["title"] == "suporte" and c["take"] == "25" for c in calls)
    assert [j.external_id for j in jobs] == ["1", "3"]  # sem a fiscal e sem repetir a 1


def test_fetch_paginates_until_total_pages():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        calls.append(page)
        return httpx.Response(200, json={"data": [dict(SAMPLE, id=page)], "totalPages": 2})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    jobs = list(SolidesCollector(client, delay_seconds=0, max_pages=5).fetch("suporte"))
    assert calls == [1, 2]
    assert [j.external_id for j in jobs] == ["1", "2"]


def test_remote_only_queries_only_remote_and_accepts_service_titles():
    calls: list[dict] = []
    items = [
        dict(SAMPLE, id=1, title="Atendente de Call Center", jobType="remoto"),
        dict(SAMPLE, id=2, title="Consultor de Vendas", jobType="remoto"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"data": items, "totalPages": 1})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    collector = SolidesCollector(client, delay_seconds=0, cities=["Recife - PE"])
    jobs = list(collector.fetch("teleatendimento", remote_only=True))

    assert len(calls) == 1 and calls[0]["jobsType"] == "remoto" and "locations" not in calls[0]
    assert [j.title for j in jobs] == ["Atendente de Call Center"]
