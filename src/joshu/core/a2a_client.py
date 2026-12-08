"""
Call a remote A2A agent: a sub-agent that runs elsewhere (`kind: remote`).

The agent card (`agent_card_url`) gives the JSON-RPC endpoint and the protocol
version; a task is sent with message/send (A2A 0.3) or SendMessage (1.0) and
the answer read from its artifacts and status message. A bearer token, when
given, is only sent to the host the card was fetched from.

A remote agent can't ask the user anything through Joshu: if it stops for
input, its task is canceled and its question returned to the model.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

import httpx

logger = logging.getLogger(__name__)

TIMEOUT = 600.0
CARD_TIMEOUT = 15.0
WAITING = {"input-required", "auth-required"}
FAILED = {"failed", "rejected", "canceled"}


class RemoteAgentError(Exception):
    """The remote agent couldn't be reached or answered with an error."""


def _state(value: Any) -> str:
    """0.3 ("input-required") and 1.0 ("TASK_STATE_INPUT_REQUIRED") alike."""
    text = str(value or "").lower()
    if text.startswith("task_state_"):
        text = text[len("task_state_") :]
    return text.replace("_", "-")


def _texts(parts: Any) -> List[str]:
    if not isinstance(parts, list):
        return []
    return [str(p["text"]) for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


class RemoteAgent:
    def __init__(self, card_url: str, token: Optional[str] = None, timeout: float = TIMEOUT):
        if urlsplit(card_url).scheme not in ("http", "https"):
            raise RemoteAgentError(f"agent_card_url must be an http(s) URL: {card_url}")
        self.card_url = card_url
        self.token = token
        self.timeout = timeout
        self._card: Optional[Dict[str, Any]] = None

    def card(self) -> Dict[str, Any]:
        if self._card is None:
            try:
                response = httpx.get(self.card_url, timeout=CARD_TIMEOUT, follow_redirects=False)
                response.raise_for_status()
                card = response.json()
            except (httpx.HTTPError, ValueError) as e:
                raise RemoteAgentError(f"Could not read the agent card at {self.card_url}: {e}")
            if not isinstance(card, dict):
                raise RemoteAgentError(f"{self.card_url} is not an agent card")
            self._card = card
        return self._card

    def endpoint(self) -> str:
        card = self.card()
        url = str(card.get("url") or "")
        interfaces = card.get("supportedInterfaces") or card.get("additionalInterfaces") or []
        if not url:  # 1.0 cards list their endpoints as interfaces
            for interface in interfaces if isinstance(interfaces, list) else []:
                if not isinstance(interface, dict):
                    continue
                binding = str(interface.get("protocolBinding") or interface.get("transport") or "")
                if binding.upper() == "JSONRPC":
                    url = str(interface.get("url") or "")
                    break
        if not url:
            raise RemoteAgentError("The agent card names no JSON-RPC endpoint")
        return urljoin(self.card_url, url)

    def version(self) -> str:
        card = self.card()
        version = str(card.get("protocolVersion") or "")
        if not version:
            for interface in card.get("supportedInterfaces") or []:
                if isinstance(interface, dict) and interface.get("protocolVersion"):
                    version = str(interface["protocolVersion"])
                    break
        return "1.0" if version.startswith("1.") else "0.3"

    def _headers(self, endpoint: str) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        version = self.version()
        headers["A2A-Version"] = "1.0" if version == "1.0" else "0.3"
        if self.token:
            # The card says where to send requests: never the token to another host
            if _origin(endpoint) != _origin(self.card_url):
                raise RemoteAgentError(
                    f"The agent card points to {_origin(endpoint)}, not {_origin(self.card_url)}: "
                    "not sending the token there"
                )
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _call(self, method: str, params: Dict[str, Any]) -> Any:
        endpoint = self.endpoint()
        body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
        try:
            response = httpx.post(
                endpoint, json=body, headers=self._headers(endpoint), timeout=self.timeout
            )
        except httpx.HTTPError as e:
            raise RemoteAgentError(f"Could not reach {endpoint}: {e}")
        if response.status_code in (401, 403):
            raise RemoteAgentError(f"{endpoint} refused the request ({response.status_code})")
        try:
            reply = response.json()
        except ValueError:
            raise RemoteAgentError(f"{endpoint} answered {response.status_code}, not JSON-RPC")
        if not isinstance(reply, dict):
            raise RemoteAgentError(f"{endpoint} answered with something other than JSON-RPC")
        if reply.get("error"):
            error = reply["error"]
            message = error.get("message") if isinstance(error, dict) else error
            raise RemoteAgentError(f"The remote agent answered with an error: {message}")
        return reply.get("result")

    def send(self, prompt: str) -> str:
        """Run `prompt` as a task and return the agent's answer."""
        version = self.version()
        message = {
            "messageId": uuid.uuid4().hex,
            "role": "ROLE_USER" if version == "1.0" else "user",
            "parts": [{"text": prompt} if version == "1.0" else {"kind": "text", "text": prompt}],
        }
        if version == "0.3":
            message["kind"] = "message"
        method = "SendMessage" if version == "1.0" else "message/send"
        result = self._call(method, {"message": message})
        return self._answer(result, version)

    def _answer(self, result: Any, version: str) -> str:
        if not isinstance(result, dict):
            raise RemoteAgentError("The remote agent sent no task or message")
        if "task" in result and isinstance(result["task"], dict):
            result = result["task"]
        elif "message" in result and isinstance(result["message"], dict):
            result = result["message"]
        if "status" not in result:  # a direct message
            return "\n".join(_texts(result.get("parts"))).strip()

        status = result.get("status") or {}
        state = _state(status.get("state"))
        said = "\n".join(_texts((status.get("message") or {}).get("parts"))).strip()
        answer = "\n\n".join(
            text
            for artifact in result.get("artifacts") or []
            if isinstance(artifact, dict)
            for text in _texts(artifact.get("parts"))
        ).strip()

        if state in WAITING:
            self._cancel(str(result.get("id") or ""), version)
            return (
                "The remote agent stopped to ask for input, which can't be given from here "
                f"(its task was canceled): {said or '(no question given)'}"
            )
        if state in FAILED:
            raise RemoteAgentError(f"The remote task {state}: {said or 'no reason given'}")
        if state != "completed":
            return answer or f"The remote task is {state or 'in an unknown state'}."
        return answer or said or "(the remote agent returned no answer)"

    def _cancel(self, task_id: str, version: str) -> None:
        if not task_id:
            return
        try:
            self._call("CancelTask" if version == "1.0" else "tasks/cancel", {"id": task_id})
        except RemoteAgentError as e:
            logger.debug(f"Could not cancel remote task {task_id}: {e}")
