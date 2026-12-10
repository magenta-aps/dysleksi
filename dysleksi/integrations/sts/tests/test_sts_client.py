# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.test.utils import override_settings
from integrations.sts.client import DRVItem, DRVResponse, STSClient

sts_test_settings = {
    "sts_base_url": "sts_base_url",
    "dafo_base_url": "dafo_base_url",
    "sts_username": "sts_username",
    "sts_password": "sts_password",
}


@override_settings(STS=sts_test_settings)
class STSClientTest(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.response_mock = MagicMock()
        self.session_mock = MagicMock()
        self.session_mock.get.return_value = self.response_mock
        self.sts_client = STSClient.from_settings()
        self.sts_client.session = self.session_mock

    def test_init(self):
        self.assertEqual(self.sts_client.sts_base_url, "sts_base_url")
        self.assertEqual(self.sts_client.dafo_base_url, "dafo_base_url")
        self.assertEqual(self.sts_client.sts_username, "sts_username")
        self.assertEqual(self.sts_client.sts_password, "sts_password")

    def test_get(self):
        response = self.sts_client.get("base_url", "path")
        self.assertTrue(self.sts_client.session.get.called)
        self.assertIs(response, self.response_mock)

    def test_get_token(self):
        self.response_mock.content = b"token"
        token = self.sts_client.get_token()
        self.assertEqual(token, "token")

    def test_get_data(self):
        self.response_mock.json.return_value = {"foo": "bar"}
        kwargs = {"baz": "quux"}
        with patch.object(self.sts_client, "get_token", return_value="token"):
            drv_response = self.sts_client.get_data(**kwargs)
            self.session_mock.get.assert_called_with(
                "dafo_base_url/cpr/person/1/rest/search",
                params={"format": "drv", **kwargs},
                headers={"Authorization": "SAML token"},
                timeout=60,
            )
            self.assertIsInstance(drv_response, DRVResponse)
            self.assertEqual(drv_response._content, {"foo": "bar"})

    def test_get_person_info_from_cpr(self):
        with patch.object(self.sts_client, "get_data") as mock_get_data:
            self.sts_client.get_person_info_from_cpr("cpr")
            mock_get_data.assert_called_once_with(pnr="cpr")

    def test_get_person_info_from_name(self):
        with patch.object(self.sts_client, "get_data") as mock_get_data:
            self.sts_client.get_person_info_from_name("first name", "last name")
            mock_get_data.assert_called_once_with(
                fornavn="first name", efternavn="last name"
            )


class DRVResponseTest(SimpleTestCase):
    def test_iterates_over_results_yielding_drv_items(self):
        client = None
        content = {"results": [{"foo": "bar"}, {"baz": "quux"}]}
        instance = DRVResponse(client, content)
        items = list(instance)
        self.assertTrue(all(isinstance(item, DRVItem) for item in items))
        self.assertEqual(items[0]._content, {"foo": "bar"})
        self.assertEqual(items[1]._content, {"baz": "quux"})


class DRVItemTest(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.content = {
            "pnr": "cpr",
            "navn": [{"fornavn": "fornavn", "efternavn": "efternavn"}],
            "mor": [{"personnummer": "mor_cpr", "navn": "mor navn"}],
            "far": [{"personnummer": "far_cpr", "navn": "far navn"}],
        }
        self.instance = DRVItem(None, self.content)

    def test_get_name_value_missing_key(self):
        self.assertIsNone(self.instance._get_name_value("missing key"))

    def test_cpr_property(self):
        self.assertEqual(self.instance.cpr, "cpr")

    def test_first_name_property(self):
        self.assertEqual(self.instance.first_name, "fornavn")

    def test_last_name_property(self):
        self.assertEqual(self.instance.last_name, "efternavn")

    def test_parents(self):
        self.assertListEqual(
            list(self.instance.parents()),
            [
                {"cpr": "mor_cpr", "first_name": "mor", "last_name": "navn"},
                {"cpr": "far_cpr", "first_name": "far", "last_name": "navn"},
            ],
        )
