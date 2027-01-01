"""Uvicorn's HTTP protocol, with a way to send interim responses."""

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

from asgidav.patience import INTERIM


class InterimProtocol(H11Protocol):
    """Offers :data:`INTERIM` to the application; see ``asgidav.patience``."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        app = self.app

        async def with_interim(scope, receive, send) -> None:
            if scope["type"] == "http":
                extensions = {**(scope.get("extensions") or {}), INTERIM: self.interim}
                scope = {**scope, "extensions": extensions}
            await app(scope, receive, send)

        self.app = with_interim

    def interim(self) -> bool:
        """Send ``100 Continue``, unless the real response has begun."""
        if self.transport.is_closing() or (
            self.conn.our_state is not h11.SEND_RESPONSE
        ):
            return False
        event = h11.InformationalResponse(
            status_code=100, headers=[], reason=b"Continue"
        )
        if output := self.conn.send(event):
            self.transport.write(output)
        return True
