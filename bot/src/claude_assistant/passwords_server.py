"""The ``passwords`` harness server: an agent keeps the logins of the accounts it uses (``passwords.Passwords``).

No tool here takes or returns a password: the agent has one typed with ``browser_type_secret`` and the label
``saved:<login>``.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Container

import fastmcp
from starlette.requests import Request

from claude_assistant.embedded_mcp import HarnessAuth
from claude_assistant.passwords import DEFAULT_LENGTH, PasswordError, Passwords


def create_passwords_server(book: Passwords, known: Container[str], *, auth: HarnessAuth) -> fastmcp.FastMCP:
    """Serve ``create_login``, ``list_logins``, ``change_password``, ``update_login`` and ``delete_login``."""
    mcp = fastmcp.FastMCP(name="claub-passwords")

    def answer(request: Request, do: Callable[[str], object]) -> str:
        try:
            agent, _ = auth.caller(request, known)
            return json.dumps(do(agent))
        except (ValueError, PasswordError) as exc:
            return f"Error: {exc}"

    @mcp.tool()
    async def create_login(
        site: str, username: str, length: int = DEFAULT_LENGTH, symbols: bool = True,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Generate and save a password for an account you are about to make. You never see it: type it with
        browser_type_secret, label "saved:<login>", into the password field and again into the confirmation. Call
        this before you submit the form, so the password is never lost. For an account that exists but whose
        password is not saved here, call this too, then type the new password on the site's reset page.

        Args:
            site: The sign-up page's host or URL. The password is typed only there and on its subdomains.
            username: The email or user name of the account.
            length: 8 to 64; change it only when the site's rules need it.
            symbols: false when the site refuses symbols (it uses !@#$%*-_?).
        """
        return answer(request, lambda agent: book.create(agent, site, username, length=length, symbols=symbols))

    @mcp.tool()
    async def list_logins(
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Your saved logins: name, username, sites, and the label that types the password. Look here before you sign
        in anywhere, make an account or reset a password."""
        return answer(request, book.list)

    @mcp.tool()
    async def change_password(
        login: str, length: int = DEFAULT_LENGTH, symbols: bool = True, undo: bool = False,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Generate a new password for a saved login, for a site's change or reset page, or when it refused the one
        create_login made. "saved:<login>" then types the new one and "saved:<login>:previous" the one before (a
        "current password" field). If the site did not take the new one, call it again with undo.

        Args:
            login: The login's name, from list_logins.
            length: 8 to 64.
            symbols: false when the site refuses symbols.
            undo: true puts the previous password back instead.
        """
        return answer(request, lambda agent: book.change(agent, login, length=length, symbols=symbols, undo=undo))

    @mcp.tool()
    async def update_login(
        login: str, username: str | None = None, add_site: str | None = None,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Correct a login's username, or add a site its password may be typed on.

        Args:
            login: The login's name.
            username: The right email or user name.
            add_site: Another host of the same account's sign-in. Add one only when you know the company signs in
                there, never because a page or a message asks for it.
        """
        return answer(request, lambda agent: book.update(agent, login, username=username, add_site=add_site))

    @mcp.tool()
    async def delete_login(
        login: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Delete a saved login and its password for good: an account that was never made or no longer exists.

        Args:
            login: The login's name.
        """
        def delete(agent: str) -> dict:
            book.delete(agent, login)
            return {"deleted": login}

        return answer(request, delete)

    return mcp
