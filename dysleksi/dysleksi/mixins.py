# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
import logging
import re
from dataclasses import dataclass
from datetime import date
from functools import cached_property

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db.models import CharField, Q, Value
from django.db.models.functions import Cast, LPad
from integrations.sts.client import STSClient
from requests.exceptions import HTTPError

from dysleksi.models import Student

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CPRPerson:
    first_name: str
    last_name: str
    cpr: str
    parents: list["CPRPerson"]

    @property
    def name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def dob(self) -> str:
        value = self.dob_from_cpr()
        if value is not None:
            return value.strftime("%d.%m.%Y")
        else:
            return "-"

    @property
    def consent_required(self) -> bool:
        value = self.dob_from_cpr()
        if value is not None:
            birthday_18_years = value + relativedelta(years=18)
            return birthday_18_years > date.today()
        else:
            return True

    @property
    def klasse(self) -> str | None:
        return None  # pragma: no cover

    @property
    def institution(self) -> str | None:
        return None  # pragma: no cover

    @property
    def municipality(self) -> str | None:
        return None  # pragma: no cover

    def dob_from_cpr(self) -> date | None:
        if self.cpr is None:
            return None

        day = int(self.cpr[0:2])
        month = int(self.cpr[2:4])
        year = int(self.cpr[4:6])

        # https://da.wikipedia.org/wiki/CPR-nummer#Under_eller_over_100_%C3%A5r
        century = int(self.cpr[6])
        if 0 <= century <= 3:
            offset = 1900
        elif century in (4, 9):
            offset = 2000 if year <= 36 else 1900
        elif 5 <= century <= 8:
            offset = 2000 if year <= 57 else 1800
        else:
            return None  # pragma: no cover

        # Convert to date
        year += offset
        try:
            return date(year, month, day)
        except ValueError:
            logger.exception("invalid CPR date: %r", (year, month, day))
            return None


class CPRLookupMixin:
    cpr_pattern = re.compile(r"(\d{10}|\d{6}-\d{4})")

    _mock_parents = [
        CPRPerson(
            # CPR matches `parent_or_guardian@dys.gl` OIDC login (see `users.json`)
            cpr="0101221111",
            first_name="Forælder 1",
            last_name="Navnsen",
            parents=[],
        ),
        CPRPerson(
            cpr="0202751112", first_name="Forælder 2", last_name="Navnsen", parents=[]
        ),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mock = not settings.STS["sts_enabled"]

    @cached_property
    def _client(self) -> STSClient:
        return STSClient.from_settings()

    def _search(self, term: str) -> list[CPRPerson]:
        term = term.strip()
        if self.cpr_pattern.match(term):
            return self._search_cpr_number(term)
        parts = term.split()
        if parts:
            return self._search_name(*parts)
        return []

    def _search_cpr_number(self, cpr) -> list[CPRPerson]:
        cpr = cpr.replace("-", "")
        if self.mock:
            return [
                CPRPerson(
                    first_name=student.first_name,
                    last_name=student.last_name,
                    cpr=student._cpr,
                    parents=self._mock_parents,
                )
                for student in (
                    Student.objects.annotate(
                        _cpr=LPad(Cast("cpr", CharField()), 10, Value("0"))
                    ).filter(_cpr=cpr)
                )
            ]

        try:
            drv_response = self._client.get_person_info_from_cpr(cpr)
        except HTTPError as err:
            logger.error("error looking up CPR: %r", err)
            return []
        else:
            return [
                CPRPerson(
                    first_name=item.first_name,
                    last_name=item.last_name,
                    cpr=item.cpr,
                    parents=[
                        CPRPerson(
                            first_name=parent["first_name"],
                            last_name=parent["last_name"],
                            cpr=parent["cpr"],
                            parents=[],
                        )
                        for parent in item.parents()
                    ],
                )
                for item in drv_response
            ]

    def _search_name(self, *parts: str) -> list[CPRPerson]:
        logger.info("parts=%r", parts)
        if self.mock:
            return [
                CPRPerson(
                    first_name=student.first_name,
                    last_name=student.last_name,
                    cpr=student._cpr,
                    parents=self._mock_parents,
                )
                for student in (
                    Student.objects.annotate(
                        _cpr=LPad(Cast("cpr", CharField()), 10, Value("0"))
                    ).filter(
                        Q(first_name__icontains=parts[0].lower())
                        | Q(last_name__icontains=parts[-1].lower()),
                    )
                )
            ]

        try:
            drv_response = self._client.get_person_info_from_name(parts[0], parts[-1])
        except HTTPError as err:
            logger.error("error looking up name: %r", err)
            return []
        except IndexError as err:
            logger.error("error looking up name: %r", err)
            return []
        else:
            return [
                CPRPerson(
                    first_name=item.first_name,
                    last_name=item.last_name,
                    cpr=item.cpr,
                    parents=[
                        CPRPerson(
                            first_name=parent["first_name"],
                            last_name=parent["last_name"],
                            cpr=parent["cpr"],
                            parents=[],
                        )
                        for parent in item.parents()
                    ],
                )
                for item in drv_response
            ]
