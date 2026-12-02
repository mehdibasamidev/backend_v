import logging

import requests
from django.conf import settings

from config.utils.exceptions import AppException


logger = logging.getLogger("apps")


class XuiApiException(AppException):
    default_message = "3x-ui panel error"


class XuiClientNotFound(XuiApiException):
    """The panel answered successfully but has no client for this email."""

    default_message = "3x-ui client was not found"


class ThreeXUiClient:
    """
    Thin wrapper around the 3x-ui (MHSanaei) panel REST API v3.5+.

    Auth is a static Bearer API token (Settings -> Security -> API Token
    on the panel) - no login/session/cookie handling needed, every
    request just carries the Authorization header.
    """

    def __init__(self, base_url=None, api_token=None):
        # Must include any custom path prefix the panel is mounted under,
        # e.g. "https://epanel.example.com:2087/bmehdib" (NOT just the host).
        self.base_url = (base_url or settings.XUI_PANEL_BASE_URL).rstrip("/")
        self.api_token = api_token or settings.XUI_API_TOKEN
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_token}",
            "Accept": "application/json",
        })

    def _url(self, path):
        return f"{self.base_url}{path}"

    def _request(self, method, path, **kwargs):
        response = self.session.request(method, self._url(path), timeout=15, **kwargs)
        response.raise_for_status()
        payload = response.json()
        if not payload.get("success", True):
            msg = payload.get("msg") or "Unknown 3x-ui error"
            # The panel's decode errors name a field but not the value we
            # sent, which turns every schema mismatch into guesswork. Log
            # what actually went over the wire.
            logger.error(
                "3x-ui rejected %s %s: %s | request body: %s",
                method,
                path,
                msg,
                kwargs.get("json") or kwargs.get("data"),
            )
            raise XuiApiException(msg)
        return payload

    def add_client(self, email, total_gb, expiry_time_ms, inbound_ids, limit_ip=0, tg_id=0):
        """
        Creates the client and attaches it to every inbound in inbound_ids
        in one call. uuid/subId are generated server-side when omitted -
        fetch them afterwards with get_client().
        """
        payload = {
            "client": {
                "email": email,
                "totalGB": total_gb,
                "expiryTime": expiry_time_ms,
                "tgId": tg_id,
                "limitIp": limit_ip,
                "enable": True,
            },
            "inboundIds": inbound_ids,
        }
        return self._request("POST", "/panel/api/clients/add", json=payload)

    def get_client(self, email):
        """Returns {client, externalLinks, inboundIds, usedTraffic}."""
        try:
            payload = self._request("GET", f"/panel/api/clients/get/{email}")
        except XuiApiException as exc:
            # A deleted client is answered differently across panel builds:
            # a failure whose msg is "Obtain (record not found)" here, or
            # success with a null obj below. Both mean the client is gone,
            # so callers must not treat them as a retryable panel error.
            message = getattr(exc, "message", "") or str(exc)
            if "not found" in message.lower():
                raise XuiClientNotFound(
                    f"Client '{email}' was not found on the panel."
                ) from exc
            raise
        details = payload.get("obj")
        if details is None:
            raise XuiClientNotFound(f"Client '{email}' was not found on the panel.")
        return details

    def bulk_adjust(self, emails, add_days=0, add_bytes=0, flow=None):
        """
        Shifts expiry/quota for one or more clients (values may be
        negative). Clients with unlimited expiry (expiryTime=0) or
        unlimited traffic (totalGB=0) are skipped for that field by the
        panel itself - matches our own volume_gb/duration "0 = unlimited"
        convention.
        """
        payload = {"emails": emails, "addDays": add_days, "addBytes": add_bytes}
        if flow is not None:
            payload["flow"] = flow
        return self._request("POST", "/panel/api/clients/bulkAdjust", json=payload)

    def update_client(self, email, client_payload):
        """
        Replaces a client's row wholesale - the panel does NOT patch, so the
        payload must carry every field that should survive. Fetch with
        get_client() first and modify what you need.

        Used for renewals, where the expiry has to be SET rather than
        shifted: bulkAdjust only adds days, which on an already-expired
        client just moves the old past date forward and silently short-
        changes the customer.
        """
        return self._request(
            "POST",
            f"/panel/api/clients/update/{email}",
            json=client_payload,
        )

    def bulk_reset_traffic(self, emails):
        """Zeroes up/down counters. A renewal resets the client to exactly
        the renewed quota, so the meter starts clean."""
        return self._request(
            "POST",
            "/panel/api/clients/bulkResetTraffic",
            json={"emails": emails},
        )

    def get_traffic(self, email):
        payload = self._request("GET", f"/panel/api/clients/traffic/{email}")
        traffic = payload.get("obj")
        # This is deliberately different from a timeout / 5xx: a null obj
        # is the panel's normal successful answer for an absent client. The
        # caller may safely mark that subscription as removed from the panel.
        if traffic is None:
            raise XuiClientNotFound(f"Client '{email}' was not found on the panel.")
        return traffic

    def get_links(self, email):
        """List of per-location config strings (vless://, vmess://, ...)."""
        payload = self._request("GET", f"/panel/api/clients/links/{email}")
        return payload.get("obj") or []

    def list_inbounds(self):
        """
        Every inbound on the panel as {id, remark, protocol, port, enable,
        ...}, ordered by id.

        /options rather than /list: /list embeds each inbound's full client
        list (uuids, passwords) plus a traffic row per client, so it grows
        with the customer count and drags secrets through here for nothing.
        """
        payload = self._request("GET", "/panel/api/inbounds/options")
        inbounds = payload.get("obj")
        if inbounds is None:
            return []
        if not isinstance(inbounds, list):
            raise XuiApiException("The panel returned an unexpected inbound list")
        return inbounds

    def delete_client(self, email):
        return self._request("POST", f"/panel/api/clients/del/{email}")

    def bulk_enable(self, emails):
        return self._request("POST", "/panel/api/clients/bulkEnable", json={"emails": emails})

    def bulk_disable(self, emails):
        return self._request("POST", "/panel/api/clients/bulkDisable", json={"emails": emails})
