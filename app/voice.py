"""Pluggable WhatsApp voice-note transcription with an optional OpenAI adapter."""

from __future__ import annotations

import logging
from typing import Optional, Protocol
from urllib.parse import urlparse

import httpx

from app.config import AppSettings, TenantConfig

logger = logging.getLogger(__name__)


class VoiceTranscriber(Protocol):
    async def transcribe(
        self, tenant: TenantConfig, media_id: str, mock_transcript: str = ""
    ) -> Optional[str]: ...


async def transcribe_meta_audio(
    settings: AppSettings,
    tenant: TenantConfig,
    media_id: str,
    mock_transcript: str = "",
) -> Optional[str]:
    if settings.whatsapp_mode != "live":
        return mock_transcript.strip() or None
    if not settings.openai_api_key or not media_id:
        return None

    token = settings.get_whatsapp_token_for_tenant(tenant.tenant_id)
    headers = {"Authorization": f"Bearer {token}"}
    media_endpoint = (
        f"https://graph.facebook.com/{settings.whatsapp_api_version}/{media_id}"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            metadata_response = await client.get(media_endpoint, headers=headers)
            metadata_response.raise_for_status()
            media_url = str(metadata_response.json().get("url", ""))
            host = (urlparse(media_url).hostname or "").lower()
            allowed_host = (
                host == "facebook.com"
                or host.endswith(".facebook.com")
                or host.endswith(".fbsbx.com")
                or host.endswith(".fbcdn.net")
            )
            if urlparse(media_url).scheme != "https" or not allowed_host:
                logger.warning("Meta returned an unexpected media host for %s", tenant.tenant_id)
                return None
            media_response = await client.get(media_url, headers=headers)
            media_response.raise_for_status()
            if len(media_response.content) > 25 * 1024 * 1024:
                return None

            content_type = media_response.headers.get("content-type", "audio/ogg")
            suffix = "mp3" if "mpeg" in content_type else "ogg"
            transcription_response = await client.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                data={"model": "whisper-1"},
                files={"file": (f"voice-note.{suffix}", media_response.content, content_type)},
                timeout=30.0,
            )
            transcription_response.raise_for_status()
            return str(transcription_response.json().get("text", "")).strip() or None
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("Voice-note transcription failed for %s: %s", tenant.tenant_id, exc)
        return None


class MetaVoiceTranscriber:
    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    async def transcribe(
        self, tenant: TenantConfig, media_id: str, mock_transcript: str = ""
    ) -> Optional[str]:
        return await transcribe_meta_audio(
            self.settings, tenant, media_id, mock_transcript
        )
