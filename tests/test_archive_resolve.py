"""Tests for utils/archive_resolve.py: which links of old editions are archived, and how."""

import socket
import struct
import sys
import threading
import time
from datetime import date
from http.client import RemoteDisconnected
from pathlib import Path

import pytest
import requests
import responses
import yaml
from urllib3.exceptions import MaxRetryError
from urllib3.exceptions import NameResolutionError
from urllib3.exceptions import NewConnectionError
from urllib3.exceptions import ProtocolError

sys.path.append(str(Path(__file__).parent.parent / "utils"))

import archive_resolve
import wayback
from tidy_conf import links

TODAY = date(2026, 11, 6)
TANZANIA_SPONSOR = [
    "20211206210540",
    "20231209151121",
    "20241004214743",
    "20250618114933",
    "20261018085052",
]


def _edition(year: int, start: date, end: date | None = None, conference: str = "PyCon Tanzania", **fields) -> dict:
    return {"conference": conference, "year": year, "start": start, "end": end or start, **fields}


def _wrapped(outer: BaseException, cause: BaseException) -> BaseException:
    outer.__cause__ = cause
    return outer


def _dns_failure() -> requests.ConnectionError:
    resolution = NameResolutionError("gone.example", None, socket.gaierror(-2, "Name or service not known"))
    return requests.ConnectionError(MaxRetryError(None, "/", resolution))


def _refused() -> requests.ConnectionError:
    refused = _wrapped(NewConnectionError(None, "Failed to establish a new connection"), ConnectionRefusedError(111))
    return requests.ConnectionError(MaxRetryError(None, "/", refused))


def _reset() -> requests.ConnectionError:
    return requests.ConnectionError(
        ProtocolError("Connection aborted.", ConnectionResetError(104, "Connection reset by peer")),
    )


@pytest.fixture()
def tanzania() -> list[dict]:
    """PyCon Tanzania as the data held it: the 2024 edition on the old domain, the 2026 one on the new."""
    return [
        _edition(
            2024,
            date(2024, 12, 3),
            date(2024, 12, 4),
            link="https://pycon.or.tz/",
            sponsor="https://pycon.or.tz/sponsor/",
            coc="https://pycon.tz/conduct/",
        ),
        _edition(
            2026,
            date(2026, 11, 25),
            date(2026, 11, 27),
            link="https://pycon.tz/",
            sponsor="https://pycon.or.tz/sponsor/",
        ),
    ]


@pytest.fixture(autouse=True)
def _clean_redirect_records(monkeypatch):
    monkeypatch.delenv(links.REDIRECT_RECORDS_ENV, raising=False)
    links.REDIRECT_RECORDS.clear()
    yield
    links.REDIRECT_RECORDS.clear()


class TestHasYear:
    @pytest.mark.parametrize(
        "url",
        [
            "https://2024.pycon.de/",
            "https://pycon.hk/2024/",
            "https://pydata.org/global2023/",
            "https://pretalx.com/pycon-lithuania-2025/cfp",
            "https://ep2024.europython.eu/",
            "https://pycon.fr/1999/",
        ],
    )
    def test_year_urls(self, url):
        assert archive_resolve.has_year(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://pycon.or.tz/sponsor/",
            "https://pycon25.uber.space/en/",
            "https://indico.cern.ch/event/1375573/",
            "https://pycon.de/",
            "https://example.org/12024/",
        ],
    )
    def test_yearless_urls(self, url):
        assert not archive_resolve.has_year(url)


class TestSuperseded:
    """An edition is superseded once it has ended and the series has a later edition."""

    def test_old_edition_with_later_one(self, tanzania):
        assert archive_resolve.superseded(tanzania, TODAY) == [tanzania[0]]

    def test_latest_edition_is_never_superseded(self, tanzania):
        """Even once it has ended."""
        assert archive_resolve.superseded(tanzania, date(2027, 6, 1)) == [tanzania[0]]

    def test_edition_that_has_not_ended(self):
        entries = [_edition(2026, date(2026, 11, 10)), _edition(2027, date(2027, 11, 10))]

        assert archive_resolve.superseded(entries, date(2026, 11, 10)) == []

    def test_later_edition_of_another_series_does_not_count(self):
        entries = [_edition(2024, date(2024, 12, 3)), _edition(2026, date(2026, 11, 25), conference="PyCon Kenya")]

        assert archive_resolve.superseded(entries, TODAY) == []


class TestSupersededCandidates:
    def test_yearless_live_urls_of_superseded_editions(self, tanzania):
        candidates = archive_resolve.superseded_candidates(tanzania, TODAY)

        assert [(c.entry["year"], c.field, c.url, c.reason) for c in candidates] == [
            (2024, "link", "https://pycon.or.tz/", "superseded"),
            (2024, "sponsor", "https://pycon.or.tz/sponsor/", "superseded"),
            (2024, "coc", "https://pycon.tz/conduct/", "superseded"),
        ]

    @pytest.mark.parametrize(
        "url",
        [
            "https://forms.gle/jQVrF3sXSQKBCHcM7",
            "https://docs.google.com/forms/d/e/1FAIpQLSf/viewform",
            "https://forms.office.com/r/abc123",
            "https://example.typeform.com/to/abc",
            "https://tally.so/r/abc",
        ],
    )
    def test_forms_are_left_alone(self, url):
        entries = [
            _edition(2024, date(2024, 4, 22), cfp_link=url, finaid="https://pytexas.org/finaid/"),
            _edition(2025, date(2025, 4, 23)),
        ]

        candidates = archive_resolve.superseded_candidates(entries, TODAY)

        assert [(c.field, c.url) for c in candidates if c.field != "link"] == [
            ("finaid", "https://pytexas.org/finaid/"),
        ]

    def test_other_google_docs_pages_are_still_candidates(self):
        url = "https://docs.google.com/document/d/abc/edit"
        entries = [_edition(2024, date(2024, 4, 22), cfp_link=url), _edition(2025, date(2025, 4, 23))]

        assert ("cfp_link", url) in [(c.field, c.url) for c in archive_resolve.superseded_candidates(entries, TODAY)]

    def test_year_urls_and_archive_links_are_left_alone(self):
        entries = [
            _edition(
                2024,
                date(2024, 4, 22),
                conference="PyCon Germany",
                link="https://2024.pycon.de/",
                cfp_link="https://web.archive.org/web/20240101000000/https://pycon.de/cfp/",
                finaid="https://pycon.de/financial-aid/",
            ),
            _edition(2025, date(2025, 4, 23), conference="PyCon Germany", link="https://2025.pycon.de/"),
        ]

        candidates = archive_resolve.superseded_candidates(entries, TODAY)

        assert [(c.field, c.url) for c in candidates] == [("finaid", "https://pycon.de/financial-aid/")]


class TestResolve:
    def test_tanzania_2024_gets_the_capture_from_its_own_time(self, tanzania):
        candidates = archive_resolve.superseded_candidates(tanzania, TODAY)

        outcomes = archive_resolve.resolve(
            [c for c in candidates if c.field == "sponsor"],
            lookup=lambda url: TANZANIA_SPONSOR,
            delay=0,
            spacing=0,
        )

        expected = "https://web.archive.org/web/20241004214743/https://pycon.or.tz/sponsor/"
        assert tanzania[0]["sponsor"] == expected
        assert tanzania[1]["sponsor"] == "https://pycon.or.tz/sponsor/"
        assert [(o.new_url, o.detail) for o in outcomes] == [(expected, "capture 20241004214743")]

    def test_one_lookup_per_url(self):
        url = "https://pycon.se/"
        entries = [_edition(year, date(year, 11, 1), conference="PyCon Sweden", link=url) for year in (2022, 2023)]
        candidates = [archive_resolve.Candidate(entry, "link", url, "superseded") for entry in entries]
        lookups = []

        archive_resolve.resolve(
            candidates,
            lookup=lambda u: lookups.append(u) or ["20221020000000"],
            delay=0,
            spacing=0,
        )

        assert lookups == [url]
        # Each edition gets the capture from its own time, from the same listing
        assert entries[0]["link"] == "https://web.archive.org/web/20221020000000/https://pycon.se/"
        assert entries[1]["link"] == "https://web.archive.org/web/20221020000000/https://pycon.se/"

    def test_field_listed_twice_is_resolved_once(self, tanzania):
        candidate = archive_resolve.superseded_candidates(tanzania, TODAY)[0]

        outcomes = archive_resolve.resolve(
            [candidate, candidate],
            lookup=lambda url: TANZANIA_SPONSOR,
            delay=0,
            spacing=0,
        )

        assert len(outcomes) == 1

    def test_no_capture_keeps_the_url(self, tanzania):
        candidate = archive_resolve.superseded_candidates(tanzania, TODAY)[0]

        (outcome,) = archive_resolve.resolve([candidate], lookup=lambda url: ["20261018085052"], delay=0, spacing=0)

        assert outcome.new_url is None
        assert outcome.detail == "no capture on or before 2024-12-04"
        assert tanzania[0]["link"] == "https://pycon.or.tz/"

    def test_failed_lookup_keeps_the_url(self, tanzania):
        candidate = archive_resolve.superseded_candidates(tanzania, TODAY)[0]

        def fail(url):
            raise wayback.WaybackError("CDX request returned HTTP 503")

        (outcome,) = archive_resolve.resolve([candidate], lookup=fail, delay=0, spacing=0)

        assert outcome.new_url is None
        assert outcome.detail.startswith("lookup failed")
        assert tanzania[0]["link"] == "https://pycon.or.tz/"


class TestProbe:
    """Only a lasting failure counts as broken: replacing a link is not undone."""

    @pytest.mark.parametrize(("status", "broken"), [(404, True), (410, True), (403, False), (429, False), (500, False)])
    @responses.activate
    def test_status(self, status, broken):
        responses.add(responses.GET, "https://example.org/", status=status)

        assert links.probe("https://example.org/").broken is broken

    @pytest.mark.parametrize(
        ("error", "kind", "broken"),
        [
            # The exception chains requests raises, as seen against real hosts and sockets
            (_dns_failure(), "connection", True),
            (_refused(), "connection", True),
            (requests.exceptions.SSLError("certificate has expired"), "connection", True),
            (_reset(), "reset", False),
            (
                requests.ConnectionError(ProtocolError("Connection aborted.", RemoteDisconnected("closed"))),
                "reset",
                False,
            ),
            (requests.Timeout("slow"), "timeout", False),
            (requests.exceptions.InvalidURL("bad url"), "InvalidURL", False),
        ],
    )
    @responses.activate
    def test_errors(self, error, kind, broken):
        responses.add(responses.GET, "https://example.org/", body=error)

        result = links.probe("https://example.org/")

        assert result.status is None
        assert result.error == kind
        assert result.broken is broken

    def test_reset_by_a_live_server_is_not_broken(self):
        """A site that is up but resets one connection keeps its link."""
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()

        def reset_once():
            connection, _ = server.accept()
            connection.recv(1024)
            # Linger 0 makes close() send a reset instead of a normal end
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            connection.close()

        thread = threading.Thread(target=reset_once, daemon=True)
        thread.start()
        try:
            result = links.probe(f"http://127.0.0.1:{server.getsockname()[1]}/")
        finally:
            thread.join(timeout=5)
            server.close()

        assert result.error == "reset"
        assert not result.broken

    def test_refused_connection_is_broken(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.close()  # nothing listens on the port now

        result = links.probe(f"http://127.0.0.1:{port}/")

        assert result.error == "connection"
        assert result.broken

    @responses.activate
    def test_redirect_elsewhere(self):
        responses.add(responses.GET, "https://pythoncamp.de/", status=301, headers={"Location": "https://barcamps.eu/"})
        responses.add(responses.GET, "https://barcamps.eu/", status=200)

        result = links.probe("https://pythoncamp.de/")

        assert result.final_url == "https://barcamps.eu/"
        assert result.redirects_elsewhere


class TestCheckLinks:
    """The weekly link check: every live URL once, broken ones on ended editions become candidates."""

    def test_broken_url_on_ended_edition(self):
        entry = _edition(2024, date(2024, 12, 3), link="https://pycon.or.tz/")

        candidates = archive_resolve.check_links(
            [entry],
            TODAY,
            request=lambda url: links.Probe(url, url, 404),
        )

        assert [(c.field, c.reason) for c in candidates] == [("link", "broken")]

    def test_broken_url_on_upcoming_edition_is_left_alone(self):
        entry = _edition(2026, date(2026, 11, 25), link="https://pycon.tz/")

        candidates = archive_resolve.check_links([entry], TODAY, request=lambda url: links.Probe(url, url, 404))

        assert candidates == []

    def test_each_url_requested_once(self, tanzania):
        requested = []

        archive_resolve.check_links(
            tanzania,
            TODAY,
            request=lambda url: requested.append(url) or links.Probe(url, url, 200),
        )

        assert sorted(requested) == [
            "https://pycon.or.tz/",
            "https://pycon.or.tz/sponsor/",
            "https://pycon.tz/",
            "https://pycon.tz/conduct/",
        ]

    def test_archive_links_are_not_requested(self):
        entry = _edition(2020, date(2020, 1, 1), link="https://web.archive.org/web/20200101000000/https://x.org/")
        requested = []

        archive_resolve.check_links([entry], TODAY, request=lambda url: requested.append(url))

        assert requested == []

    def test_checks_coc(self):
        """Coc is a URL field like the others."""
        entry = _edition(2024, date(2024, 1, 1), coc="https://pycon.tz/conduct/")
        requested = []

        archive_resolve.check_links(
            [entry],
            TODAY,
            request=lambda url: requested.append(url) or links.Probe(url, url, 200),
        )

        assert requested == ["https://pycon.tz/conduct/"]


class TestFollowMastodon:
    def test_moved_accounts_updated_each_checked_once(self):
        old, new = "https://mastodon.social/@pycon", "https://fosstodon.org/@pycon"
        entries = [{"mastodon": old}, {"mastodon": old}, {"mastodon": "https://fosstodon.org/@other"}, {}]
        checked = []

        updated = archive_resolve.follow_mastodon(
            entries,
            check=lambda url: checked.append(url) or (new if url == old else None),
        )

        assert updated == 2
        assert checked == [old, "https://fosstodon.org/@other"]
        assert [e.get("mastodon") for e in entries] == [new, new, "https://fosstodon.org/@other", None]


class TestMain:
    """The command edits the data files in place and reports what it changed and kept."""

    @pytest.fixture()
    def repo(self, tmp_path, tanzania):
        data = tmp_path / "_data"
        data.mkdir()
        (data / "conferences.yml").write_text(yaml.safe_dump([tanzania[1]]), encoding="utf-8")
        (data / "archive.yml").write_text(yaml.safe_dump([tanzania[0]]), encoding="utf-8")
        return tmp_path

    def _run(self, repo, monkeypatch, lookup):
        monkeypatch.setattr(archive_resolve.wayback, "captures", lookup)
        monkeypatch.setattr(
            archive_resolve.wayback,
            "host_captures",
            lambda host, urls, until: {wayback.page_key(url): lookup(url) for url in urls if lookup(url)},
        )
        archive_resolve.main(
            [
                "--base",
                str(repo),
                "--today",
                TODAY.isoformat(),
                "--no-probe",
                "--delay",
                "0",
                "--spacing",
                "0",
                "--changes",
                str(repo / "changes.md"),
                "--needs",
                str(repo / "needs.md"),
                "--summary",
                str(repo / "summary.md"),
            ],
        )

    def test_replaces_and_reports(self, repo, monkeypatch):
        captures = {"https://pycon.or.tz/sponsor/": TANZANIA_SPONSOR, "https://pycon.or.tz/": ["20241001000000"]}

        self._run(repo, monkeypatch, lambda url: captures.get(url, []))

        (old,) = yaml.safe_load((repo / "_data" / "archive.yml").read_text(encoding="utf-8"))
        assert old["link"] == "https://web.archive.org/web/20241001000000/https://pycon.or.tz/"
        assert old["sponsor"] == "https://web.archive.org/web/20241004214743/https://pycon.or.tz/sponsor/"
        assert old["coc"] == "https://pycon.tz/conduct/"
        (current,) = yaml.safe_load((repo / "_data" / "conferences.yml").read_text(encoding="utf-8"))
        assert current["sponsor"] == "https://pycon.or.tz/sponsor/"

        changes = (repo / "changes.md").read_text(encoding="utf-8").splitlines()
        assert changes == [
            "- PyCon Tanzania 2024: `link` https://pycon.or.tz/ → "
            "https://web.archive.org/web/20241001000000/https://pycon.or.tz/",
            "- PyCon Tanzania 2024: `sponsor` https://pycon.or.tz/sponsor/ → "
            "https://web.archive.org/web/20241004214743/https://pycon.or.tz/sponsor/",
        ]
        # The coc has no capture and keeps its link; nothing goes to the PR's Needs block
        assert old["coc"] == "https://pycon.tz/conduct/"
        assert (repo / "needs.md").read_text(encoding="utf-8") == ""

    def test_nothing_replaced_leaves_the_files_alone(self, repo, monkeypatch):
        before = (repo / "_data" / "archive.yml").read_text(encoding="utf-8")

        self._run(repo, monkeypatch, lambda url: [])

        assert (repo / "_data" / "archive.yml").read_text(encoding="utf-8") == before
        assert (repo / "changes.md").read_text(encoding="utf-8") == ""

    def test_summary_counts(self, repo, monkeypatch):
        captures = {"https://pycon.or.tz/sponsor/": TANZANIA_SPONSOR}

        self._run(repo, monkeypatch, lambda url: captures.get(url, []))

        report = (repo / "summary.md").read_text(encoding="utf-8")
        assert "- Pointed to an archived page: 1" in report
        assert "- No capture from their edition's time: 2" in report
        assert "- Left for the next run (refused, or out of time): 0" in report


def _candidates(*urls: str, end: date = date(2024, 12, 4)) -> list[archive_resolve.Candidate]:
    return [archive_resolve.Candidate(_edition(2024, end, end, link=url), "link", url, "superseded") for url in urls]


class TestLookupPlan:
    """Pages of one host share a request; shared hosts and lone pages get their own."""

    def test_pages_of_a_host_share_one_request(self):
        plan = archive_resolve.lookup_plan(
            _candidates("https://www.pycon.ru/", "https://pycon.ru/cfp", "https://pycon.tz/conduct/"),
        )

        assert plan == [
            ("pycon.ru", ["https://www.pycon.ru/", "https://pycon.ru/cfp"]),
            (None, ["https://pycon.tz/conduct/"]),
        ]

    def test_shared_hosts_are_looked_up_page_by_page(self):
        urls = ("https://docs.google.com/forms/d/a/viewform", "https://docs.google.com/forms/d/b/viewform")

        assert archive_resolve.lookup_plan(_candidates(*urls)) == [(None, [urls[0]]), (None, [urls[1]])]

    def test_url_used_twice_is_asked_for_once(self):
        plan = archive_resolve.lookup_plan(_candidates("https://pycon.se/", "https://pycon.se/", "https://pycon.se/x"))

        assert plan == [("pycon.se", ["https://pycon.se/", "https://pycon.se/x"])]


class TestResolveByHost:
    def test_host_request_answers_every_page(self):
        candidates = _candidates("https://www.pycon.ru/", "https://pycon.ru/cfp", "https://pycon.ru/#sponsors")
        asked = []

        def lookup_host(host, urls, until):
            asked.append((host, urls, until))
            return {"pycon.ru": ["20240804181747"], "pycon.ru/cfp": ["20240717201233"]}

        outcomes = archive_resolve.resolve(candidates, lookup=pytest.fail, lookup_host=lookup_host, delay=0, spacing=0)

        assert asked == [
            (
                "pycon.ru",
                ["https://www.pycon.ru/", "https://pycon.ru/cfp", "https://pycon.ru/#sponsors"],
                date(2024, 12, 18),
            ),
        ]
        assert [o.new_url for o in outcomes] == [
            "https://web.archive.org/web/20240804181747/https://www.pycon.ru/",
            "https://web.archive.org/web/20240717201233/https://pycon.ru/cfp",
            "https://web.archive.org/web/20240804181747/https://pycon.ru/#sponsors",
        ]

    def test_page_missing_from_the_host_answer_has_no_capture(self):
        candidates = _candidates("https://pycon.ru/", "https://pycon.ru/partneram")

        outcomes = archive_resolve.resolve(
            candidates,
            lookup_host=lambda host, urls, until: {"pycon.ru": ["20240804181747"]},
            delay=0,
            spacing=0,
        )

        assert [o.kind for o in outcomes] == ["replaced", "no-capture"]


class TestTurnedAway:
    """After a refusal the run backs off 10, 20 and 40 s, then stops and leaves the rest for the next run."""

    @pytest.fixture()
    def slept(self, monkeypatch):
        slept: list[float] = []
        monkeypatch.setattr(archive_resolve.time, "sleep", slept.append)
        return slept

    def test_stops_once_backoff_is_spent(self, slept):
        candidates = _candidates("https://a.org/", "https://b.org/", "https://c.org/")
        asked = []

        def lookup(url):
            asked.append(url)
            if url == "https://b.org/":
                raise wayback.WaybackBlockedError("Connection refused")
            return ["20241001000000"]

        outcomes = archive_resolve.resolve(candidates, lookup=lookup, delay=0, spacing=0)

        assert asked == ["https://a.org/"] + ["https://b.org/"] * 4
        assert slept == [10.0, 20.0, 40.0]
        assert [o.kind for o in outcomes] == ["replaced", "deferred", "deferred"]
        assert candidates[2].entry["link"] == "https://c.org/"

    def test_refusal_that_lifts_carries_on(self, slept):
        refusals = iter([True, True])

        def lookup(url):
            if url == "https://b.org/" and next(refusals, False):
                raise wayback.WaybackBlockedError("Connection refused")
            return ["20241001000000"]

        outcomes = archive_resolve.resolve(
            _candidates("https://a.org/", "https://b.org/", "https://c.org/"),
            lookup=lookup,
            delay=0,
            spacing=0,
        )

        assert slept == [10.0, 20.0]
        assert [o.kind for o in outcomes] == ["replaced", "replaced", "replaced"]

    def test_each_refusal_starts_the_backoff_again(self, slept):
        refused = {"https://a.org/": iter([True]), "https://b.org/": iter([True])}

        def lookup(url):
            if next(refused[url], False):
                raise wayback.WaybackBlockedError("Connection refused")
            return ["20241001000000"]

        archive_resolve.resolve(_candidates("https://a.org/", "https://b.org/"), lookup=lookup, delay=0, spacing=0)

        assert slept == [10.0, 10.0]

    def test_backoff_budget_caps_the_waiting(self, slept):
        def refuse(url):
            raise wayback.WaybackBlockedError("Connection refused")

        outcomes = archive_resolve.resolve(
            _candidates("https://a.org/"),
            lookup=refuse,
            delay=0,
            spacing=0,
            backoff_budget=25,
        )

        assert slept == [10.0]
        assert [o.kind for o in outcomes] == ["deferred"]

    def test_other_failures_do_not_stop_the_run(self, slept):
        def lookup(url):
            if url == "https://a.org/":
                raise wayback.WaybackError("HTTP 503")
            return ["20241001000000"]

        outcomes = archive_resolve.resolve(
            _candidates("https://a.org/", "https://b.org/"),
            lookup=lookup,
            delay=0,
            spacing=0,
        )

        assert [o.kind for o in outcomes] == ["failed", "replaced"]
        assert slept == []


class TestTimeBudget:
    def test_out_of_time_leaves_the_rest_for_the_next_run(self, monkeypatch):
        monkeypatch.setattr(archive_resolve.time, "sleep", lambda s: None)
        ticks = iter([0, 0, 0, 700])  # start, before a, before b, before c
        asked = []

        outcomes = archive_resolve.resolve(
            _candidates("https://a.org/", "https://b.org/", "https://c.org/"),
            lookup=lambda url: asked.append(url) or ["20241001000000"],
            delay=0,
            spacing=0,
            time_budget=600,
            clock=lambda: next(ticks),
        )

        assert asked == ["https://a.org/", "https://b.org/"]
        assert [o.kind for o in outcomes] == ["replaced", "replaced", "deferred"]
        assert "600 s" in outcomes[2].detail


class TestBatches:
    def test_pause_after_every_batch(self, monkeypatch):
        slept: list[float] = []
        monkeypatch.setattr(archive_resolve.time, "sleep", slept.append)
        candidates = _candidates(*(f"https://site{n}.org/" for n in range(25)))

        archive_resolve.resolve(candidates, lookup=lambda url: [], delay=5, batch_size=10, spacing=1)

        # 1 s between requests within a batch, 5 s instead after every 10th
        assert slept == [1] * 9 + [5] + [1] * 9 + [5] + [1] * 4


class TestRequestAll:
    def test_every_url_answered_and_sites_not_overloaded(self):
        lock = threading.Lock()
        running: dict[str, int] = {}
        most: dict[str, int] = {}

        def request(url):
            host = links.site_host(url)
            with lock:
                running[host] = running.get(host, 0) + 1
                most[host] = max(most.get(host, 0), running[host])
            time.sleep(0.01)
            with lock:
                running[host] -= 1
            return links.Probe(url, url, 200)

        urls = [f"https://site{n % 3}.org/page{n}" for n in range(30)]

        results = archive_resolve.request_all(urls, request)

        assert set(results) == set(urls)
        assert max(most.values()) <= archive_resolve.PER_HOST

    def test_hosts_are_interleaved(self, monkeypatch):
        monkeypatch.setattr(archive_resolve, "WORKERS", 1)
        order = []
        lock = threading.Lock()

        def request(url):
            with lock:
                order.append(url)
            return links.Probe(url, url, 200)

        urls = [f"https://big.org/{n}" for n in range(4)] + ["https://small.org/"]

        archive_resolve.request_all(urls, request)

        assert order[:2] == ["https://big.org/0", "https://small.org/"]
