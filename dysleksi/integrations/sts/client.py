# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from django.conf import settings
from requests import Session


class STSClient:
    def __init__(
        self,
        sts_base_url,
        dafo_base_url,
        sts_username,
        sts_password,
        timeout=60,
    ):
        # Credentials, etc.
        self.sts_base_url = sts_base_url
        self.dafo_base_url = dafo_base_url
        self.sts_username = sts_username
        self.sts_password = sts_password
        self.timeout = timeout
        # Session
        self.session = Session()
        self.session.verify = True

    @classmethod
    def from_settings(cls):
        return cls(**{k: v for k, v in settings.STS.items() if k != "sts_enabled"})

    def get(self, base_url, path, params=None, headers=None):
        response = self.session.get(
            f"{base_url}{path}",
            params=params,
            headers=headers,
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response

    def get_token(self):
        response = self.get(
            self.sts_base_url,
            "/get_token_passive",
            params={"username": self.sts_username, "password": self.sts_password},
        )
        return response.content.decode("utf-8")

    def get_data(self, **params):
        response = self.get(
            self.dafo_base_url,
            "/cpr/person/1/rest/search",
            params={"format": "drv", **params},
            headers={"Authorization": f"SAML {self.get_token()}"},
        )
        return DRVResponse(self, response.json())

    def get_person_info_from_cpr(self, cpr: str):
        return self.get_data(pnr=cpr)

    def get_person_info_from_name(self, first_name: str, last_name: str):
        return self.get_data(fornavn=first_name, efternavn=last_name)


class DRVResponse:
    def __init__(self, client: STSClient, content: dict):
        self._client = client
        self._content = content

    def __iter__(self):
        for item in self._content.get("results", []):
            yield DRVItem(self._client, item)


class DRVItem:
    def __init__(self, client: STSClient, content: dict):
        self._client = client
        self._content = content

    @property
    def cpr(self):
        return self._content["pnr"]

    @property
    def first_name(self):
        return self._get_name_value("fornavn")

    @property
    def last_name(self):
        return self._get_name_value("efternavn")

    def parents(
        self,
        keys=("mor", "far"),  # TODO: add "værge" or similar
    ):
        for key in keys:
            for entry in self._content.get(key, []):
                first_name, last_name = entry["navn"].split(maxsplit=1)
                yield {
                    "cpr": entry["personnummer"],
                    "first_name": first_name,
                    "last_name": last_name,
                }

    def _get_name_value(self, key: str) -> str | None:
        try:
            return self._content["navn"][0][key]
        except (IndexError, KeyError):
            return None
