"""Declarative YAML search slot engine (Spec 06)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urljoin

import httpx
import yaml
from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, ValidationError

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import extract_links_and_passcodes, normalize_share_url
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.slots.base import RawCandidate, SearchSlot
from pan_cli.slots.loader import build_slot_http_client

_SELECTOR_SUFFIX = re.compile(r"::(?:text|attr\(\s*([\w:-]+)\s*\))$")


class _SearchConfig(BaseModel):
    url: str
    method: str = "GET"
    mode: Literal["html", "json"] = "html"
    item_selector: str = ""
    title_selector: str = ""
    detail_url_selector: str = ""
    max_details: int = Field(default=3, ge=0)
    items_path: str = "data"
    title_field: str = "title"
    url_field: str = "url"
    passcode_field: str | None = None


def _extract_json_path(payload: Any, path: str) -> Any:
    current = payload
    for segment in [p for p in path.split(".") if p]:
        if isinstance(current, dict):
            current = current.get(segment)
        elif isinstance(current, list) and segment.isdigit():
            idx = int(segment)
            current = current[idx] if 0 <= idx < len(current) else None
        else:
            return None
    return current


class _DetailConfig(BaseModel):
    content_selector: str
    custom_link_regex: str | None = None


class _YamlConfig(BaseModel):
    name: str = Field(min_length=1)
    enabled: bool = False
    priority: int = 50
    use_proxy: bool = False
    domains: list[str] = Field(default_factory=list)
    search: _SearchConfig
    detail: _DetailConfig


def _select_value(root: Tag, selector: str) -> str:
    suffix = _SELECTOR_SUFFIX.search(selector)
    css = selector[: suffix.start()] if suffix else selector
    node = root.select_one(css) if css else root
    if node is None:
        return ""
    if suffix and suffix[1]:
        value = node.get(suffix[1])
        return value.strip() if isinstance(value, str) else ""
    return node.get_text(" ", strip=True)


class YamlSearchSlot(SearchSlot):
    """Executes declarative YAML search/detail scraping definitions."""

    def __init__(
        self,
        yaml_path: Path,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.yaml_path = yaml_path
        self.config = config
        self._client = client
        try:
            definition = _YamlConfig.model_validate(
                yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            )
            pattern = definition.detail.custom_link_regex
            self._link_regex = re.compile(pattern) if pattern else None
        except (OSError, UnicodeError, yaml.YAMLError, ValidationError, re.error) as exc:
            raise PanCliError(
                ErrorCode.CONFIG_ERROR, f"YAML 插槽定义无效：{yaml_path.name}"
            ) from exc
        self._definition = definition
        self.name = definition.name
        self.enabled = definition.enabled
        self.priority = definition.priority
        self.use_proxy = definition.use_proxy

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0:
            return []
        if self._client is not None:
            return await self._search(self._client, keyword, limit)
        async with build_slot_http_client(self.config, use_proxy=self.use_proxy) as client:
            return await self._search(client, keyword, limit)

    async def _search(
        self, client: httpx.AsyncClient, keyword: str, limit: int
    ) -> list[RawCandidate]:
        settings = self._definition.search
        if settings.mode == "html" and not settings.max_details:
            return []

        for domain in self._definition.domains or [""]:
            url = settings.url.format(domain=domain.rstrip("/"), keyword=quote(keyword, safe=""))
            try:
                response = await client.request(settings.method.upper(), url, follow_redirects=True)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                break
        else:
            raise last_error

        if settings.mode == "json":
            return self._parse_json_results(response, keyword, limit)

        soup = BeautifulSoup(response.text, "html.parser")
        pages: dict[str, str] = {}
        for item in soup.select(settings.item_selector):
            href = _select_value(item, settings.detail_url_selector)
            if not href:
                continue
            page_url = urljoin(str(response.url), href)
            if httpx.URL(page_url).scheme not in {"http", "https"}:
                continue
            pages.setdefault(page_url, _select_value(item, settings.title_selector) or keyword)
            if len(pages) == settings.max_details:
                break

        results = await asyncio.gather(
            *(self._read_detail(client, url, title) for url, title in pages.items()),
            return_exceptions=True,
        )
        candidates = []
        for result in results:
            if isinstance(result, BaseException):
                raise result
            candidates.extend(result)
        return candidates[:limit]

    def _parse_json_results(
        self, response: httpx.Response, keyword: str, limit: int
    ) -> list[RawCandidate]:
        settings = self._definition.search
        try:
            payload = response.json()
        except ValueError as exc:
            raise PanCliError(ErrorCode.SLOT_ERROR, f"{self.name} 未返回有效 JSON。") from exc
        items = _extract_json_path(payload, settings.items_path)
        if not isinstance(items, list):
            return []
        results: list[RawCandidate] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_url = item.get(settings.url_field)
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            raw_pwd = item.get(settings.passcode_field) if settings.passcode_field else None
            try:
                drive, _, canonical, passcode = normalize_share_url(
                    raw_url, raw_pwd if isinstance(raw_pwd, str) else None
                )
            except ValueError:
                continue
            title_val = item.get(settings.title_field)
            title = (
                title_val.strip() if isinstance(title_val, str) and title_val.strip() else keyword
            )
            results.append(
                RawCandidate(
                    source=self.name,
                    source_title=title,
                    share_url=canonical,
                    passcode=passcode,
                    drive_type=drive,
                    page_url=str(response.url),
                )
            )
            if len(results) >= limit:
                break
        return results

    async def _read_detail(
        self, client: httpx.AsyncClient, url: str, title: str
    ) -> list[RawCandidate]:
        response = await client.get(url, follow_redirects=True)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        html = "\n".join(
            str(node) for node in soup.select(self._definition.detail.content_selector)
        )
        page_url = str(response.url)
        if self._link_regex is None:
            return extract_links_and_passcodes(
                html, default_source=self.name, default_title=title, page_url=page_url
            )

        results = []
        for match in self._link_regex.finditer(html):
            fields = match.groupdict()
            groups = match.groups()
            link = fields.get("url") or fields.get("link") or (groups[0] if groups else match[0])
            code = fields.get("passcode") or fields.get("pwd") or fields.get("password")
            if not code and not fields and len(groups) > 1:
                code = groups[1]
            try:
                drive, _, canonical, passcode = normalize_share_url(link or "", code)
            except ValueError:
                continue
            results.append(
                RawCandidate(
                    source=self.name,
                    source_title=title,
                    share_url=canonical,
                    passcode=passcode,
                    drive_type=drive,
                    page_url=page_url,
                )
            )
        return results
