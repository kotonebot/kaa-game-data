from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import requests

CNB_WEB = "https://cnb.cool"
CNB_API = "https://api.cnb.cool"
CNB_SLUG = "kotonebot/kbot-apps/kaa-game-data"
CNB_ACCEPT = "application/vnd.cnb.web+json"
CNB_API_ACCEPT = "application/vnd.cnb.api+json"
CNB_PART_LIMIT = 67108864
CNB_PART_SIZE = 62914560
GITHUB_MIRROR = "https://mirror.1ichika.de"
GH_RELEASE_SUB = "kotonebot/kaa-game-data/releases/latest/download"

_UPLOAD_RETRIES = 3
_UPLOAD_BACKOFF = (1.0, 2.0, 4.0)


class CnbError(RuntimeError):
    """CNB 交互失败。"""


@dataclass(frozen=True)
class RemoteAsset:
    name: str
    size: int
    hash_algo: str
    hash_value: str


class CnbClient:
    def __init__(
        self,
        slug: str,
        token: str,
        *,
        api: str = CNB_API,
        web: str = CNB_WEB,
        timeout: tuple[float, float] = (10.0, 120.0),
    ) -> None:
        self.slug = slug
        self.token = token
        self.api = api
        self.web = web
        self.timeout = timeout
        self._session = requests.Session()

    def _require_token(self) -> None:
        if not self.token:
            raise CnbError("missing CNB_TOKEN")

    @staticmethod
    def _describe(resp: requests.Response) -> str:
        return f"HTTP {resp.status_code}: {resp.text[:500]}"

    def get_release_by_tag(self, tag: str) -> dict | None:
        resp = self._session.get(
            f"{self.web}/{self.slug}/-/releases/tags/{tag}",
            headers={"accept": CNB_ACCEPT},
            timeout=self.timeout,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CnbError(f"get release {tag} failed: {self._describe(resp)}")
        return resp.json()["release"]

    def create_release(
        self,
        tag: str,
        *,
        title: str,
        body: str,
        target_commitish: str,
        make_latest: str = "true",
    ) -> str:
        self._require_token()
        resp = self._session.post(
            f"{self.api}/{self.slug}/-/releases",
            headers={
                "accept": CNB_ACCEPT,
                "authorization": f"Bearer {self.token}",
                "content-type": "application/json",
            },
            json={
                "tag_name": tag,
                "target_commitish": target_commitish,
                "title": title,
                "body": body,
                "draft": False,
                "prerelease": False,
                "make_latest": make_latest,
            },
            timeout=self.timeout,
        )
        if resp.status_code != 201:
            raise CnbError(f"create release {tag} failed: {self._describe(resp)}")
        try:
            payload = resp.json()
            if not isinstance(payload, dict) or "id" not in payload:
                raise ValueError("missing id")
            return str(payload["id"])
        except (ValueError, KeyError, TypeError):
            created = self.get_release_by_tag(tag)
            if created is None:
                raise CnbError(f"release {tag} created but id unavailable")
            return str(created["id"])

    def list_assets(self, release: dict) -> list[RemoteAsset]:
        assets: list[RemoteAsset] = []
        for a in release.get("assets", []):
            raw_size = a.get("size_in_byte")
            if raw_size is None:
                raw_size = a.get("size")
            if raw_size is None:
                raise CnbError(f"asset size missing: keys={sorted(a.keys())}")
            assets.append(
                RemoteAsset(
                    name=a["name"],
                    size=int(raw_size or 0),
                    hash_algo=a.get("hash_algo", ""),
                    hash_value=a.get("hash_value", ""),
                )
            )
        return assets

    def list_releases(self) -> list[dict]:
        headers = {"accept": CNB_ACCEPT}
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        resp = self._session.get(
            f"{self.api}/{self.slug}/-/releases",
            headers=headers,
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise CnbError(f"list releases failed: {self._describe(resp)}")
        body = resp.json()
        if isinstance(body, list):
            return body
        if isinstance(body, dict):
            for key in ("releases", "items", "data"):
                if isinstance(body.get(key), list):
                    return body[key]
        raise CnbError("unexpected releases response shape")

    def upload_asset(self, release_id: str, path: Path) -> None:
        self._require_token()
        resp = self._session.post(
            f"{self.api}/{self.slug}/-/releases/{release_id}/asset-upload-url",
            headers={
                "accept": CNB_API_ACCEPT,
                "authorization": f"Bearer {self.token}",
                "content-type": "application/json",
            },
            json={
                "asset_name": path.name,
                "size": path.stat().st_size,
                "overwrite": False,
                "ttl": 0,
            },
            timeout=self.timeout,
        )
        if resp.status_code != 201:
            raise CnbError(f"get upload url for {path.name} failed: {self._describe(resp)}")
        payload = resp.json()
        self._put_asset(payload["upload_url"], path)
        self._verify_asset(payload["verify_url"])

    def _put_asset(self, url: str, path: Path) -> None:
        for attempt in range(_UPLOAD_RETRIES):
            try:
                with path.open("rb") as fh:
                    resp = self._session.put(
                        url,
                        data=fh,
                        headers={"content-type": "application/octet-stream"},
                        timeout=self.timeout,
                    )
                if resp.status_code in (200, 201):
                    return
                if 400 <= resp.status_code < 500:
                    raise CnbError(f"upload {path.name} failed: {self._describe(resp)}")
                if attempt == _UPLOAD_RETRIES - 1:
                    raise CnbError(f"upload {path.name} failed: {self._describe(resp)}")
            except requests.exceptions.RequestException as exc:
                if attempt == _UPLOAD_RETRIES - 1:
                    raise CnbError(f"upload {path.name} failed: {exc}") from exc
            time.sleep(_UPLOAD_BACKOFF[attempt])

    def _verify_asset(self, url: str) -> None:
        for attempt in range(_UPLOAD_RETRIES):
            try:
                resp = self._session.post(
                    url,
                    headers={
                        "accept": CNB_API_ACCEPT,
                        "authorization": f"Bearer {self.token}",
                    },
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    return
                if 400 <= resp.status_code < 500:
                    raise CnbError(f"verify upload failed: {self._describe(resp)}")
                if attempt == _UPLOAD_RETRIES - 1:
                    raise CnbError(f"verify upload failed: {self._describe(resp)}")
            except requests.exceptions.RequestException as exc:
                if attempt == _UPLOAD_RETRIES - 1:
                    raise CnbError(f"verify upload failed: {exc}") from exc
            time.sleep(_UPLOAD_BACKOFF[attempt])

    def delete_release(self, release_id: str) -> None:
        self._require_token()
        resp = self._session.delete(
            f"{self.api}/{self.slug}/-/releases/{release_id}",
            headers={"accept": CNB_ACCEPT, "authorization": f"Bearer {self.token}"},
            timeout=self.timeout,
        )
        if resp.status_code not in (200, 204):
            raise CnbError(f"delete release {release_id} failed: {self._describe(resp)}")
