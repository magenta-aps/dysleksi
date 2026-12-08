# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from datetime import date
from unittest.mock import MagicMock

from django.test import SimpleTestCase
from integrations.pitu.client import PituClient
from requests.exceptions import HTTPError

from dysleksi.mixins import CPRLookupMixin, CPRPerson
from dysleksi.tests.base import DyslexiaTest


class TestCPRPerson(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.person1 = self._get_instance("1511154444")
        self.person2 = self._get_instance("1511998888")
        self.person3 = self._get_instance(None)
        self.person4 = self._get_instance("9999991111")  # invalid date

    def _get_instance(self, cpr) -> CPRPerson:
        return CPRPerson(cpr=cpr, first_name="", last_name="", parents=[])

    def test_dob_from_cpr(self):
        self.assertEqual(self.person1.dob_from_cpr(), date(2015, 11, 15))
        self.assertEqual(self.person2.dob_from_cpr(), date(1899, 11, 15))
        self.assertIsNone(self.person3.dob_from_cpr())
        self.assertIsNone(self.person4.dob_from_cpr())

    def test_dob(self):
        self.assertEqual(self.person1.dob, "15.11.2015")
        self.assertEqual(self.person2.dob, "15.11.1899")
        self.assertEqual(self.person3.dob, "-")
        self.assertEqual(self.person4.dob, "-")

    def test_consent_required(self):
        self.assertTrue(self.person1.consent_required)
        self.assertFalse(self.person2.consent_required)
        self.assertTrue(self.person3.consent_required)
        self.assertTrue(self.person4.consent_required)


class TestCPRLookupMixin(DyslexiaTest):
    def get_instance(self, mock=True):
        instance = CPRLookupMixin()
        instance.mock = mock
        if mock is False:
            instance._client = MagicMock()
        return instance

    def test_client_property(self):
        instance = self.get_instance()
        self.assertIsInstance(instance._client, PituClient)

    def test_searching_empty_term_returns_empty_list(self):
        instance = self.get_instance()
        empty_list = instance._search("")
        self.assertIsInstance(empty_list, list)
        self.assertEqual(len(empty_list), 0)

    def test_search_handles_cpr(self):
        instance = self.get_instance()
        cpr_persons = instance._search(str(self.adult.cpr))
        self.assertIsInstance(cpr_persons, list)
        self.assertEqual(len(cpr_persons), 1)
        self.assertEqual(cpr_persons[0].cpr, str(self.adult.cpr))

    def test_search_handles_name(self):
        instance = self.get_instance()
        cpr_persons = instance._search(self.adult.get_full_name())
        self.assertIsInstance(cpr_persons, list)
        self.assertEqual(len(cpr_persons), 1)
        self.assertEqual(cpr_persons[0].cpr, str(self.adult.cpr))

    def test_calls_pitu_cpr_lookup(self):
        instance = self.get_instance(mock=False)
        instance._search(str(self.adult.cpr))
        instance._client.get_person_info_from_cpr.assert_called_once_with(
            str(self.adult.cpr)
        )

    def test_calls_pitu_name_lookup(self):
        instance = self.get_instance(mock=False)
        instance._search(self.adult.get_full_name())
        instance._client.get_person_info_from_name.assert_called_once_with(
            self.adult.first_name, self.adult.last_name
        )

    def test_cpr_lookup_handles_pitu_exceptions(self):
        instance = self.get_instance(mock=False)
        instance._client.get_person_info_from_cpr.side_effect = HTTPError()
        cpr_persons = instance._search(str(self.adult.cpr))
        self.assertIsInstance(cpr_persons, list)
        self.assertEqual(len(cpr_persons), 0)

    def test_name_lookup_handles_pitu_exceptions(self):
        instance = self.get_instance(mock=False)
        for exception in (HTTPError, IndexError):
            with self.subTest(exception=exception):
                instance._client.get_person_info_from_name.side_effect = exception()
                cpr_persons = instance._search(self.adult.get_full_name())
                self.assertIsInstance(cpr_persons, list)
                self.assertEqual(len(cpr_persons), 0)
